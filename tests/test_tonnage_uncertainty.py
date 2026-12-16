"""Tonnage (bulk density) and volume uncertainty from the accuracy assessment."""
import os

import numpy as np
import pytest

from volcalc import compute_volume, load_surface
from volcalc.io_vector import read_polygons
from volcalc.materials import DENSITY_UNITS, MATERIAL_DENSITY, from_t_per_m3, mass, to_t_per_m3
from volcalc.volume import VolumeSettings, combined_uncertainty

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEM = os.path.join(HERE, "sample_data", "synthetic_dem.tif")
POLYS = os.path.join(HERE, "sample_data", "synthetic_polygons.geojson")


@pytest.fixture(scope="module")
def site():
    s = load_surface(DEM)
    return s, read_polygons(POLYS, s.crs)


def test_density_units():
    assert to_t_per_m3(1.0, "ton/yd3") == pytest.approx(1.18655, rel=1e-4)
    assert to_t_per_m3(100.0, "lb/ft3") == pytest.approx(1.60185, rel=1e-4)
    assert from_t_per_m3(to_t_per_m3(1.4, "ton/yd3"), "ton/yd3") == pytest.approx(1.4)
    assert mass(907.18474, "ton") == pytest.approx(1000.0)
    assert set(DENSITY_UNITS) >= {"t/m3", "ton/yd3", "lb/ft3"} and MATERIAL_DENSITY["Gravel"] > 1


def test_tonnage_and_uncertainty(site):
    s, polys = site
    name, poly, _ = polys[0]
    r = compute_volume(s, poly, VolumeSettings(density=1.6, material="Gravel"), name=name, site_sigma_z=0.05)
    assert r.tonnage == pytest.approx(r.net_conv["m3"] * 1.6) and r.material == "Gravel"
    un = r.uncertainty
    assert un["sigma_z"] == 0.05 and "accuracy" in un["source"]
    assert un["surface"] == pytest.approx(0.05 * r.integrated_area)
    assert un["total"] == pytest.approx(np.hypot(un["surface"], un["base"]))
    assert un["total_95"] == pytest.approx(1.96 * un["total"])
    assert un["pct"] == pytest.approx(100 * un["total"] / r.net)
    assert un["tonnage"] == pytest.approx(r.to_m3(un["total"]) * 1.6)
    # the volume's own σz wins over the site's
    r2 = compute_volume(s, poly, VolumeSettings(sigma_z=0.2), name=name, site_sigma_z=0.05)
    assert r2.uncertainty["sigma_z"] == 0.2 and r2.uncertainty["source"] == "volume settings" and r2.tonnage is None
    # neither -> none
    assert compute_volume(s, poly, VolumeSettings(), name=name).uncertainty is None
    # a flat base set by elevation has no base-fit term
    r3 = compute_volume(s, poly, VolumeSettings(base="custom", custom_z=r.base_stats["perimeter_z_min"]),
                        name=name, site_sigma_z=0.05)
    assert r3.uncertainty["base"] == 0.0
    # changing the density later needs no recompute
    r.set_density(None)
    assert r.tonnage is None and r.uncertainty["tonnage"] is None


def test_combined_uncertainty(site):
    s, polys = site
    rs = [compute_volume(s, p, VolumeSettings(), name=n, site_sigma_z=0.05) for n, p, _ in polys]
    c = combined_uncertainty(rs)
    assert c["surface"] == pytest.approx(sum(r.uncertainty["surface"] for r in rs))  # shared σz adds up
    assert c["base"] == pytest.approx(np.sqrt(sum(r.uncertainty["base"] ** 2 for r in rs)))
    assert combined_uncertainty(rs + [compute_volume(s, polys[0][1], VolumeSettings(), name="x")]) is None


def test_csv_and_report(site, tmp_path):
    import csv

    from volcalc.io_vector import write_results_csv
    from volcalc.report import ReportMeta, build_report
    from types import SimpleNamespace

    s, polys = site
    vols = []
    for n, p, _ in polys:
        st = VolumeSettings(density=1.2, material="Road salt")
        vols.append(SimpleNamespace(name=n, polygon=p, settings=st, display={},
                                    result=compute_volume(s, p, st, name=n, site_sigma_z=0.08)))
    f = tmp_path / "r.csv"
    write_results_csv(str(f), [v.result.to_dict() for v in vols])
    row = next(csv.DictReader(open(f)))
    assert row["material"] == "Road salt" and float(row["tonnage_t"]) > 0 and float(row["uncertainty_1sigma"]) > 0
    pdf = tmp_path / "r.pdf"
    build_report(str(pdf), s, vols, ReportMeta(include_3d=False, mass_unit="ton"))
    from pypdf import PdfReader

    text = " ".join(" ".join(pg.extract_text() for pg in PdfReader(str(pdf)).pages).split())
    assert "Tonnage (US tons)" in text and "± 1σ" in text and "Road salt" in text, text[:600]
    total_t = sum(v.result.tonnage for v in vols) / 0.90718474
    assert f"{total_t:,.1f}" in text


def test_gui_material_and_site_accuracy(tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QDialog

    from volcalc import synthetic
    from volcalc.accuracy import CheckPoint, read_points, make_points
    from volcalc.gui import app as appmod
    from volcalc.gui.app import MainWindow

    QApplication.instance() or QApplication([])
    laz, pts = synthetic.accuracy_site(str(tmp_path))
    surf = load_surface(laz)
    w = MainWindow()
    w._surface_loaded(surf, laz, {"resolution": 0.1})
    b = surf.bounds
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    w._polygon_drawn(np.array([(cx - 5, cy - 5), (cx + 5, cy - 5), (cx + 5, cy + 5), (cx - 5, cy + 5)]))
    r = w.items[0].result
    assert r is not None and r.uncertainty is None and "needs checkpoints" in w.table.item(3, 0).text()

    # material for the selected volume(s), without recomputing
    class Dlg:
        def __init__(self, *a, **k):
            pass

        def exec(self):
            return QDialog.Accepted

        def values(self):
            return "Gravel", 1.7

    monkeypatch.setattr(appmod, "MaterialDialog", Dlg)
    w.edit_material()
    assert w.items[0].settings.density == 1.7 and w.items[0].result is r and r.tonnage == pytest.approx(
        r.net_conv["m3"] * 1.7)
    assert "Gravel" in w.table.item(4, 0).text()
    w._set_mass_unit("ton", remember=False)
    assert "US tons" in w.table.item(4, 0).text()

    # checkpoints in the accuracy assessment -> the volume's uncertainty follows the site's RMSEV
    rows, _ = read_points(pts, "auto", bounds=surf.bounds)
    w.set_accuracy_data({"points": [p.to_dict() for p in make_points(rows)], "settings": {}})
    w._update_uncertainty()
    un = w.items[0].result.uncertainty
    sig = w._site_sigma()
    assert un and sig and un["sigma_z"] == pytest.approx(sig[0]) and f"RMSEV of {sig[1]} checkpoints" in un["source"]
    assert w.table.item(3, 0).text().startswith("±")
    # undo restores the material
    w.undo()
    assert w.items[0].settings.density is None
    w.dirty = False
    w.close()
    del CheckPoint
