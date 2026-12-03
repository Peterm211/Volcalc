"""Accuracy tests against analytic volumes. Run: pytest -q tests"""
import math
import os
import sys

import numpy as np
import pytest
from shapely.geometry import Polygon

sys.path.insert(0, os.path.dirname(__file__))
import volcalc.synthetic as ms  # noqa: E402

from volcalc import BaseMethod, VolumeSettings, compute_volume, load_surface  # noqa: E402
from volcalc.io_vector import read_polygons  # noqa: E402


@pytest.fixture(scope="session")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("synth")
    ms.main(str(d))
    return d


@pytest.fixture(scope="session")
def dem(data):
    return load_surface(str(data / "synthetic_dem.tif"))


@pytest.fixture(scope="session")
def laz(data):
    return load_surface(str(data / "synthetic_piles.laz"), resolution=0.5)


@pytest.fixture(scope="session")
def polys(data, dem):
    return {n: p for n, p, _ in read_polygons(str(data / "synthetic_polygons.geojson"), dem.crs)}


@pytest.mark.parametrize("surface", ["dem", "laz"])
def test_triangulated_matches_truth(surface, dem, laz, polys):
    s = dem if surface == "dem" else laz
    tol = 0.002 if surface == "dem" else 0.005
    r = compute_volume(s, polys["cone"])
    assert r.net == pytest.approx(ms.TRUE["cone"], rel=tol)
    r = compute_volume(s, polys["paraboloid"])
    assert r.net == pytest.approx(ms.TRUE["paraboloid"], rel=tol)
    r = compute_volume(s, polys["pit"])
    assert r.fill - r.cut == pytest.approx(ms.TRUE["pit_fill"], rel=tol * 2)


def test_noise_classes_excluded(laz):
    assert 7 in laz.info["class_counts"] and 18 in laz.info["class_counts"]
    assert laz.info["points_used"] < laz.info["points_total"]


def test_fit_plane_on_planar_ground(dem, polys):
    r = compute_volume(dem, polys["cone"], VolumeSettings(base=BaseMethod.FIT_PLANE))
    assert r.net == pytest.approx(ms.TRUE["cone"], rel=0.002)
    assert r.base_stats["plane_rmse"] < 1e-3
    assert r.base_stats["plane_slope_pct"] == pytest.approx(100 * math.hypot(0.03, 0.015), rel=1e-3)


def test_flat_bases_ordering(dem, polys):
    p = polys["cone"]
    v = {m: compute_volume(dem, p, VolumeSettings(base=m)).net
         for m in (BaseMethod.LOWEST, BaseMethod.AVERAGE, BaseMethod.HIGHEST)}
    assert v[BaseMethod.LOWEST] > v[BaseMethod.AVERAGE] > v[BaseMethod.HIGHEST]


def test_custom_altitude_exact(dem):
    # a square on the cone with base far below ground: net = integral(terrain - zc)
    cx, cy = ms.CONE["cx"], ms.CONE["cy"]
    sq = Polygon([(cx - 50, cy - 50), (cx + 50, cy - 50), (cx + 50, cy + 50), (cx - 50, cy + 50)])
    zc = 500.0
    r = compute_volume(dem, sq, VolumeSettings(base="custom", custom_z=zc))
    # mean ground over a square centred at (cx,cy) equals ground at centre (plane)
    expected = (ms.ground(cx, cy) - zc) * 100 * 100 + ms.TRUE["cone"]
    assert r.net == pytest.approx(expected, rel=1e-4)
    assert r.fill == pytest.approx(0, abs=1e-6)


def test_partial_cells_area(dem):
    # odd, non-grid-aligned triangle: integrated area must equal true area
    x0, y0 = ms.X0 - 100.13, ms.Y0 - 120.37
    tri = Polygon([(x0, y0), (x0 + 37.31, y0 + 3.17), (x0 + 11.9, y0 + 29.77)])
    r = compute_volume(dem, tri, VolumeSettings(base="custom", custom_z=0))
    assert r.integrated_area == pytest.approx(tri.area, rel=1e-9)


def test_densified_perimeter(dem, polys):
    r = compute_volume(dem, polys["paraboloid"], VolumeSettings(perimeter_sampling="densified", densify_spacing=2))
    assert r.net == pytest.approx(ms.TRUE["paraboloid"], rel=0.002)


def test_concave_polygon_triangulation(dem):
    # U-shaped polygon on plain ground: triangulated base must equal ground (net ~ 0)
    x, y = ms.X0 - 140, ms.Y0 + 90
    u = Polygon([(x, y), (x + 40, y), (x + 40, y + 40), (x + 30, y + 40), (x + 30, y + 10),
                 (x + 10, y + 10), (x + 10, y + 40), (x, y + 40)])
    r = compute_volume(dem, u)
    assert abs(r.net) < 1e-3 * u.area


def test_volume_unit_conversions(dem, polys):
    from volcalc.units import M3_PER_FT3, M3_PER_USFT3, US_SURVEY_FT_M, parse_volume_units

    r = compute_volume(dem, polys["cone"])
    assert r.units["xy"] == "US ft" and r.units["z"] == "US ft"
    # data in US survey feet: native volume == US survey ft³ (exact), international ft³ is 4 ppm larger
    assert r.cut_conv["usft3"] == pytest.approx(r.cut, rel=1e-12)
    assert r.cut_conv["ft3"] / r.cut_conv["usft3"] == pytest.approx(M3_PER_USFT3 / M3_PER_FT3, rel=1e-12)
    assert M3_PER_USFT3 / M3_PER_FT3 - 1 == pytest.approx(6e-6, abs=1e-7)  # (1200/3937 / 0.3048)^3 - 1
    assert r.cut_conv["m3"] == pytest.approx(r.cut * US_SURVEY_FT_M**3, rel=1e-12)
    assert r.cut_conv["yd3"] == pytest.approx(r.cut_conv["ft3"] / 27, rel=1e-12)
    assert parse_volume_units("usft3, YD3") == ["usft3", "yd3"]
    with pytest.raises(ValueError):
        parse_volume_units("gallons")


def test_base_independent_of_location():
    """Same perimeter (cocircular vertices: the hardest case for a triangulation) with noisy Z, placed at
    different map origins, must give the same base surface."""
    from volcalc.base import build_base

    rng = np.random.default_rng(7)
    t = np.linspace(0, 2 * np.pi, 9, endpoint=False) + 0.2
    rel = np.column_stack([46 * np.cos(t), 46 * np.sin(t)])
    z = 600 + rng.normal(0, 0.3, len(t))
    gx, gy = np.meshgrid(np.linspace(-40, 40, 41), np.linspace(-40, 40, 41))
    vals = []
    # whole-unit shifts: the result must not depend on how large the coordinates are
    for x0, y0 in ((0.0, 0.0), (1_450_000.0, 700_000.0), (3_000_000.0, 1_500_000.0), (500_000.0, 4_900_000.0)):
        b = build_base("triangulated", np.column_stack([rel[:, 0] + x0, rel[:, 1] + y0, z]))
        vals.append(b.evaluate(gx + x0, gy + y0))
    for v in vals[1:]:
        assert np.allclose(v, vals[0], atol=1e-6)
