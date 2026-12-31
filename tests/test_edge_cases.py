"""Outlines and data the review found wrong or unclear: a base with holes, an outline crossing itself or running
past the data, latitude / longitude files, cancelling, and the compute command's PDF. Run: pytest -q tests"""
import math
import os
import subprocess
import sys

import laspy
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import MultiPolygon, Point, Polygon, box

from volcalc import load_surface
from volcalc.cancel import Cancelled, cancellable
from volcalc.volume import VolumeSettings, compute_volume


def _flat_dem(path, crs="EPSG:32618", px=0.5, x0=500000.0, y0=4000100.0, n=200, cone=True):
    z = np.full((n, n), 100.0, np.float32)
    if cone:
        yy, xx = np.mgrid[0:n, 0:n]
        z += np.clip(5 - np.hypot(xx - n / 2, yy - n / 2) * 0.1, 0, None).astype(np.float32)
    with rasterio.open(path, "w", driver="GTiff", width=n, height=n, count=1, dtype="float32", crs=crs,
                       transform=from_origin(x0, y0, px, px), nodata=-9999) as ds:
        ds.write(z, 1)
    return path


@pytest.fixture(scope="module")
def dem(tmp_path_factory):
    return load_surface(_flat_dem(str(tmp_path_factory.mktemp("dem") / "cone.tif")))


def _centre(s):
    b = s.bounds
    return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2


def test_base_with_a_hole(dem):
    cx, cy = _centre(dem)
    donut = Point(cx, cy).buffer(40, 64).difference(Point(cx, cy).buffer(10, 64))
    r = compute_volume(dem, donut, VolumeSettings())
    whole = compute_volume(dem, Point(cx, cy).buffer(40, 64), VolumeSettings())
    inner = compute_volume(dem, Point(cx, cy).buffer(10, 64), VolumeSettings(base="custom", custom_z=100.0))
    # the hole is left out and the base follows the outer edge (the ground): the whole cone less the part over
    # the hole
    assert r.polygon_area == pytest.approx(donut.area, rel=1e-6)
    assert r.net == pytest.approx(whole.net - inner.net, rel=0.03)
    assert any("1 hole" in w for w in r.warnings)


def test_outline_crossing_itself_keeps_every_part(dem):
    cx, cy = _centre(dem)
    bowtie = Polygon([(cx - 20, cy - 20), (cx + 20, cy + 20), (cx + 20, cy - 20), (cx - 20, cy + 20)])
    r = compute_volume(dem, bowtie, VolumeSettings())
    assert r.polygon_area == pytest.approx(800.0, rel=1e-6)
    assert any("crosses itself" in w and "2 parts" in w for w in r.warnings)
    two = MultiPolygon([Point(cx - 30, cy).buffer(5), Point(cx + 30, cy).buffer(5)])
    r2 = compute_volume(dem, two, VolumeSettings())
    assert r2.polygon_area == pytest.approx(two.area, rel=1e-6)


def test_outline_past_the_data_is_reported(dem):
    b = dem.bounds
    cy = (b[1] + b[3]) / 2
    r = compute_volume(dem, box(b[2] - 20, cy - 20, b[2] + 20, cy + 20), VolumeSettings())
    assert any("outside the surface" in w and "50" in w for w in r.warnings)
    inside = compute_volume(dem, box(b[0] + 10, b[1] + 10, b[0] + 30, b[1] + 30), VolumeSettings())
    assert not any("outside the surface" in w for w in inside.warnings)


def test_latlong_dem_is_measured_in_utm(tmp_path):
    p = _flat_dem(str(tmp_path / "geo.tif"), crs="EPSG:4326", px=1e-5, x0=-75.0, y0=40.0)
    s = load_surface(p)
    assert s.info.get("reprojected_from") and "UTM" in s.info.get("reprojected_to", "")
    assert s.crs is not None and not s.crs.is_geographic
    cx, cy = _centre(s)
    r = compute_volume(s, Point(cx, cy).buffer(45, 64), VolumeSettings())
    # a cone 5 high; its radius in metres: 50 cells of 1e-5 degree (~0.85 m east-west, ~1.11 m north-south)
    assert r.units["volume_label"] in ("m³", "m3") and r.net > 0
    assert not any("geographic" in w.lower() for w in r.warnings)


def test_latlong_point_cloud_is_measured_in_utm(tmp_path):
    from volcalc.tin import read_for

    rng = np.random.default_rng(3)
    n = 60_000
    # about 40 x 40 m near 75 W 40 N, a cone 5 m high at the centre
    lon = -75.0 + rng.uniform(0, 40, n) / 85_000
    lat = 40.0 + rng.uniform(0, 40, n) / 111_000
    ex, ny = (lon + 75.0) * 85_000, (lat - 40.0) * 111_000
    z = 100 + np.clip(5 * (1 - np.hypot(ex - 20, ny - 20) / 10), 0, None)
    hdr = laspy.LasHeader(point_format=1, version="1.4")
    hdr.scales, hdr.offsets = [1e-8, 1e-8, 0.001], [-75.0, 40.0, 0.0]
    from pyproj import CRS

    hdr.add_crs(CRS.from_epsg(4326))
    las = laspy.LasData(hdr)
    las.x, las.y, las.z = lon, lat, z
    las.classification = np.full(n, 2, np.uint8)
    path = str(tmp_path / "geo.laz")
    las.write(path)
    s = load_surface(path, resolution=0.5)
    assert s.info.get("reprojected_from") and not s.crs.is_geographic
    assert getattr(s, "file_to_site", None) is not None
    cx, cy = _centre(s)
    r = compute_volume(s, Point(cx, cy).buffer(13, 64), VolumeSettings())
    assert r.net == pytest.approx(math.pi * 100 * 5 / 3, rel=0.08)
    pts = read_for(path, Point(cx, cy).buffer(13), {}, s)  # the TIN reads the file through the same mapping
    assert len(pts) > 1000 and abs(np.mean(pts[:, 0]) - cx) < 3 and abs(np.mean(pts[:, 1]) - cy) < 3


def test_cancel_stops_a_load(tmp_path):
    from volcalc.gui.app import LoadTask  # noqa: F401 - the app's tasks use the same mechanism

    p = _flat_dem(str(tmp_path / "c.tif"))
    calls = []
    stop = {"now": False}

    def report(m, f):
        calls.append(f)
        stop["now"] = True

    with pytest.raises(Cancelled):
        load_surface(p, progress=cancellable(report, lambda: stop["now"]))
    assert len(calls) == 1


def test_compute_writes_a_pdf(tmp_path):
    p = _flat_dem(str(tmp_path / "c.tif"))
    s = load_surface(p)
    cx, cy = _centre(s)
    gj = tmp_path / "v.geojson"
    gj.write_text('{"type":"FeatureCollection","features":[{"type":"Feature","properties":{"name":"Cone"},'
                  '"geometry":' + __import__("json").dumps(Point(cx, cy).buffer(40, 32).__geo_interface__) + "}]}")
    pdf = tmp_path / "r.pdf"
    out = subprocess.run([sys.executable, "-m", "volcalc", "compute", p, "--polygons", str(gj), "--out-pdf",
                          str(pdf), "--title", "Cone check", "-q"], capture_output=True, text=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert out.returncode == 0, out.stderr
    assert pdf.exists() and pdf.stat().st_size > 5000
