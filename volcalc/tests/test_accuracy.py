"""Accuracy assessment: reading points, target finding, ASPRS statistics, CLI, report, project round trip."""
import json
import math
import os

import numpy as np
import pytest
from affine import Affine

from volcalc import load_surface, synthetic
from volcalc.accuracy import (COVER_VEGETATED, ROLE_CONTROL, AccuracySettings, CheckPoint, auto_mark, find_target,
                              make_points, read_points, residuals, statement, statistics)

DX, DY, DZ = synthetic.ACC_SHIFT


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    d = tmp_path_factory.mktemp("acc")
    laz, pts = synthetic.accuracy_site(str(d))
    return {"dir": d, "laz": laz, "pts": pts, "surface": load_surface(laz)}


def _render(kind, cx, cy, px, rng, size=0.6, half=1.8, noise=0.08):
    n, ss = int(2 * half / px), 8
    xs = -half + (np.arange(n * ss) + 0.5) * px / ss
    X, Y = np.meshgrid(xs, -xs)
    a = rng.uniform(0, math.pi / 2)
    u = (X - cx) * math.cos(a) + (Y - cy) * math.sin(a)
    v = -(X - cx) * math.sin(a) + (Y - cy) * math.cos(a)
    inside = (abs(u) <= size / 2) & (abs(v) <= size / 2)
    img = np.where(inside, 1.0, 0.25) if kind == "bright" else np.where(inside, np.where((u > 0) ^ (v > 0), .95, .05), .45)
    img = img.reshape(n, ss, n, ss).mean(axis=(1, 3)) + rng.normal(0, noise, (n, n))
    return img, Affine(px, 0, -half, 0, -px, half)


@pytest.mark.parametrize("kind,px,tol", [("bright", 0.05, 0.015), ("bright", 0.1, 0.03), ("checker", 0.05, 0.01),
                                         ("checker", 0.1, 0.025)])
def test_find_target_centres(kind, px, tol):
    rng = np.random.default_rng(3)
    for _ in range(15):
        cx, cy = rng.uniform(-0.3, 0.3, 2)
        img, tr = _render(kind, cx, cy, px, rng)
        hit = find_target(img, tr, cx + rng.uniform(-0.25, 0.25), cy + rng.uniform(-0.25, 0.25), 0.9, 0.6)
        assert hit is not None and hit["method"] == kind
        assert math.hypot(hit["x"] - cx, hit["y"] - cy) < tol


def test_find_target_rejects_noise_and_unresolvable_checkerboard():
    rng = np.random.default_rng(4)
    tr = Affine(0.05, 0, -1.8, 0, -0.05, 1.8)
    assert all(find_target(rng.normal(0.4, 0.08, (72, 72)), tr, 0, 0, 0.9, 0.6) is None for _ in range(20))
    img, tr2 = _render("checker", 0.1, 0.0, 0.2, rng)  # 3 px wide: can't be resolved -> no answer, not a wrong one
    hit = find_target(img, tr2, 0.1, 0.0, 0.9, 0.6)
    assert hit is None or math.hypot(hit["x"] - 0.1, hit["y"]) < 0.1


def test_read_points_formats(tmp_path, site):
    s = site["surface"]
    rows, order = read_points(site["pts"], bounds=s.bounds)  # headerless P,N,E,Z,D
    assert order == "pnezd" and len(rows) == 12 and rows[2]["description"] == "GCP control"
    xmin, ymin, xmax, ymax = s.bounds
    assert all(xmin <= r["x"] <= xmax and ymin <= r["y"] <= ymax for r in rows)
    # same points as P,E,N,Z,D with spaces, and with a header in another order
    (tmp_path / "penzd.txt").write_text("".join(f"{r['name']} {r['x']} {r['y']} {r['z']}\n" for r in rows))
    rows2, order2 = read_points(str(tmp_path / "penzd.txt"), bounds=s.bounds)
    assert order2 == "penzd" and rows2[0]["x"] == rows[0]["x"]
    (tmp_path / "hdr.csv").write_text("Elevation,Northing,Easting,Point,Code\n" + "".join(
        f"{r['z']},{r['y']},{r['x']},{r['name']},chk\n" for r in rows))
    rows3, order3 = read_points(str(tmp_path / "hdr.csv"))
    assert order3 == "header" and rows3[0]["name"] == "GCP1" and rows3[0]["x"] == rows[0]["x"]


def test_points_reprojected_and_units(tmp_path, site):
    from pyproj import Transformer

    s = site["surface"]
    rows, _ = read_points(site["pts"], bounds=s.bounds)
    to_ll = Transformer.from_crs(32613, 4326, always_xy=True)
    lines = []
    for r in rows:  # latitude/longitude, elevations in US survey feet
        lon, lat = to_ll.transform(r["x"], r["y"])
        lines.append(f"{r['name']},{lat:.10f},{lon:.10f},{r['z'] / (1200 / 3937):.4f}\n")
    (tmp_path / "ll.csv").write_text("".join(lines))
    rows_ll, _ = read_points(str(tmp_path / "ll.csv"), "pnezd")
    pts = make_points(rows_ll, "EPSG:4326", s.crs, z_factor=1200 / 3937)
    for p, r in zip(pts, rows):
        assert abs(p.x - r["x"]) < 0.002 and abs(p.y - r["y"]) < 0.002 and abs(p.z - r["z"]) < 0.001


def test_assessment_recovers_known_shift(site):
    s = site["surface"]
    assert s.intensity is not None
    rows, _ = read_points(site["pts"], bounds=s.bounds)
    pts = make_points(rows)
    assert [p.role for p in pts].count(ROLE_CONTROL) == 1  # "GCP control" in the description
    assert auto_mark(s, pts) == 12
    res = residuals(s, pts)
    assert not any(r.flags for r in res)  # gentle ground, no voids
    st = AccuracySettings(survey_rmse_h=0.01, survey_rmse_v=0.01, target_h=0.05, target_v=0.05, legacy_95=True)
    stats = statistics(pts, res, st)
    h, nva = stats["horizontal"], stats["vertical"]["nva"]
    assert h["n"] == 11 and nva["n"] == 11  # control point left out
    assert h["mean_dx"] == pytest.approx(DX, abs=0.015) and h["mean_dy"] == pytest.approx(DY, abs=0.015)
    assert nva["mean"] == pytest.approx(DZ, abs=0.015)
    # ASPRS Edition 2 formulas
    assert h["rmse_h1"] == pytest.approx(math.hypot(h["rmse_x"], h["rmse_y"]))
    assert h["rmse_h"] == pytest.approx(math.hypot(h["rmse_h1"], 0.01))
    assert nva["rmse_v"] == pytest.approx(math.hypot(nva["rmse"], 0.01))
    assert nva["nssda_95"] == pytest.approx(1.96 * nva["rmse"])
    assert h["nssda_95"] == pytest.approx(1.7308 * h["rmse_h1"])
    assert any("systematic" in t and not ok for t, ok in stats["checks"])  # the shift is 25%+ of the target
    text = statement(stats, 100, st)
    assert "ONLY 11 checkpoints" in text and "RMSEH = " in text and "NVA accuracy was found" in text


def test_vva_blunders_and_exclusion():
    pts = [CheckPoint(f"P{i}", float(i), 0.0, 0.0) for i in range(6)]
    res = []
    from volcalc.accuracy import Residual

    for i, p in enumerate(pts):
        res.append(Residual(p.name, dz=[0.01, -0.02, 0.015, 0.30, 0.05, -0.04][i]))
    pts[4].cover = COVER_VEGETATED
    pts[5].use = False
    stats = statistics(pts, res, AccuracySettings(target_v=0.05))
    assert stats["vertical"]["nva"]["n"] == 4 and stats["vertical"]["vva"]["n"] == 1
    assert stats["n_excluded"] == 1
    assert any(b.startswith("P3") for b in stats["blunders"])  # 0.30 > 3 × 0.05


def test_cache_keeps_intensity(site, tmp_path):
    from volcalc.cache import load_surface_cache, save_surface_cache

    s = site["surface"]
    save_surface_cache(str(tmp_path / "c.vccache"), s, None)
    c = load_surface_cache(str(tmp_path / "c.vccache"))
    assert np.allclose(c.intensity, s.intensity, equal_nan=True)
    assert (c.filled_mask == s.filled_mask).all()


def test_cli_accuracy(site, tmp_path, capsys):
    pytest.importorskip("reportlab")
    from volcalc.cli import main

    main(["accuracy", site["laz"], site["pts"], "--horizontal", "intensity", "--target-v", "0.05",
          "--out-csv", str(tmp_path / "a.csv"), "--out-json", str(tmp_path / "a.json"),
          "--out-pdf", str(tmp_path / "a.pdf"), "-q"])
    out = capsys.readouterr().out
    assert "RMSEH" in out and "NVA accuracy was found" in out
    doc = json.load(open(tmp_path / "a.json"))
    assert doc["statistics"]["horizontal"]["n"] == 11 and len(doc["residuals"]) == 12
    assert os.path.getsize(tmp_path / "a.pdf") > 5000
    assert open(tmp_path / "a.csv").readline().startswith("name,role,cover,used")


def test_project_round_trip_and_report(site, tmp_path):
    pytest.importorskip("reportlab")
    from volcalc.cli import main
    from volcalc.project import Project, Site, load_project, save_project

    s = site["surface"]
    rows, _ = read_points(site["pts"], bounds=s.bounds)
    pts = make_points(rows)
    auto_mark(s, pts)
    acc = {"points": [p.to_dict() for p in pts], "settings": AccuracySettings(target_v=0.05).__dict__}
    save_project(str(tmp_path / "p.vcproj"), Project(sites=[Site("Yard", surface_path=site["laz"], accuracy=acc)]))
    back = load_project(str(tmp_path / "p.vcproj")).sites[0].accuracy
    assert [CheckPoint.from_dict(p).obs_x for p in back["points"]] == [p.obs_x for p in pts]
    # a project with checkpoints but no volumes: `volcalc report --out-pdf` writes an accuracy report
    main(["report", str(tmp_path / "p.vcproj"), "--out-pdf", str(tmp_path / "r.pdf"), "-q"])
    assert os.path.getsize(tmp_path / "r.pdf") > 5000
    with pytest.raises(SystemExit):  # nothing to do without the PDF
        main(["report", str(tmp_path / "p.vcproj"), "--out-csv", str(tmp_path / "r.csv"), "-q"])


def test_rmse_values_3d_and_csv_table(site, tmp_path):
    from volcalc.accuracy import rmse_rows, write_csv

    s = site["surface"]
    rows, _ = read_points(site["pts"], bounds=s.bounds)
    pts = make_points(rows)
    auto_mark(s, pts)
    res = residuals(s, pts)
    stats = statistics(pts, res, AccuracySettings(survey_rmse_h=0.01, survey_rmse_v=0.02))
    h, v, t3 = stats["horizontal"], stats["vertical"]["nva"], stats["three_d"]
    used = [(p, r) for p, r in zip(pts, res) if p.role != ROLE_CONTROL]
    dz = np.array([r.dz for _, r in used])
    assert v["rmse"] == pytest.approx(math.sqrt(np.mean(dz ** 2)))  # RMSEz from the residuals alone
    assert v["rmse_v"] == pytest.approx(math.hypot(v["rmse"], 0.02))
    assert t3["rmse_3d1"] == pytest.approx(math.hypot(h["rmse_h1"], v["rmse"]))  # √(RMSEx² + RMSEy² + RMSEz²)
    assert t3["rmse_3d"] == pytest.approx(math.sqrt(t3["rmse_3d1"] ** 2 + 0.01 ** 2 + 0.02 ** 2))
    names = [n for n, _, _ in rmse_rows(stats)]
    for want in ("RMSEx", "RMSEy", "RMSEH (data only, RMSEH1)", "RMSEH (with survey accuracy)",
                 "RMSEz NVA (data only, RMSEV1)", "RMSEV NVA (with survey accuracy)", "RMSE3D (with survey accuracy)"):
        assert want in names
    write_csv(str(tmp_path / "r.csv"), pts, res, stats, "m", 100.0)
    text = open(tmp_path / "r.csv").read()
    assert "statistic,points,value (m),cm" in text and "\nRMSEx,11," in text
    assert "RMSE3D =" in statement(stats, 100)
