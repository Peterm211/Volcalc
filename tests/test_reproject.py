"""Exports in another coordinate system: vectors, rasters and point clouds reprojected, elevations converted
when the vertical datum changes. Run: pytest -q tests"""
import json

import laspy
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import Point, Polygon

from volcalc.reproject import plan_export, reproject_raster, transform_fn, write_elevation_geotiff

UTM = "EPSG:32618"


def test_plan_horizontal_and_errors():
    rp = plan_export(UTM, "EPSG:4326")
    assert rp.mode == "horizontal" and not rp.changes_z and "WGS 84" in rp.describe()
    x, y = rp.xy([500000.0], [4000000.0])
    assert x[0] == pytest.approx(-75.0, abs=1e-9) and 36 < y[0] < 36.2
    # same system: nothing to do
    assert plan_export(UTM, UTM)._xy is None
    with pytest.raises(ValueError, match="no coordinate system"):
        plan_export(None, "EPSG:4326")
    with pytest.raises(ValueError, match="vertical datum must be known"):
        plan_export(UTM, "EPSG:4979")  # ellipsoidal heights, but the site's datum isn't known


def test_plan_converts_elevation_units():
    rp = plan_export("EPSG:26918+5703", "EPSG:26918+6360")  # NAVD88 metres -> NAVD88 US feet
    assert rp.changes_z
    _x, _y, z = rp.xyz([500000.0], [4000000.0], [10.0])
    assert z[0] == pytest.approx(10 / (1200 / 3937), rel=1e-9)


def test_geometry_and_raster():
    rp = plan_export(UTM, "EPSG:4326")
    g = rp.geometry(Polygon([(500000, 4000000, 7), (500100, 4000000, 7), (500100, 4000100, 8)]))
    c = np.asarray(g.exterior.coords)
    assert c.shape[1] == 3 and np.all(np.abs(c[:, 0] + 75) < 0.01) and np.allclose(c[:, 2], [7, 7, 8, 7])
    # a plane z = x / 100: still a plane after the warp, with the same values at the same places
    xs = 500000 + (np.arange(40) + 0.5) * 5
    z = np.tile(xs / 100, (30, 1)).astype(np.float32)
    out, tr = reproject_raster(z, from_origin(500000, 4000150, 5, 5), rp)
    assert np.isfinite(out).sum() > 0.8 * z.size
    r, c_ = np.argwhere(np.isfinite(out))[len(np.argwhere(np.isfinite(out))) // 2]
    lon, lat = tr.c + (c_ + 0.5) * tr.a, tr.f + (r + 0.5) * tr.e
    from pyproj import Transformer

    ex, _n = Transformer.from_crs("EPSG:4326", UTM, always_xy=True).transform(lon, lat)
    assert out[r, c_] == pytest.approx(ex / 100, abs=0.06)


def test_geotiff_export(tmp_path):
    from pyproj import CRS

    z = np.full((20, 20), 50.0, np.float32)
    z[0, 0] = np.nan
    p = str(tmp_path / "s.tif")
    write_elevation_geotiff(p, z, from_origin(500000, 4000100, 5, 5), CRS.from_user_input(UTM),
                            plan_export(UTM, "EPSG:4326"))
    with rasterio.open(p) as ds:
        assert CRS.from_wkt(ds.crs.to_wkt()).is_geographic
        d = ds.read(1)
        assert np.nanmax(np.where(d == ds.nodata, np.nan, d)) == pytest.approx(50.0)


def test_vector_and_contour_exports(tmp_path):
    from pyproj import CRS

    from volcalc import load_surface
    from volcalc.contours import ContourLine, reprojected_lines
    from volcalc.exports import export, export_polygons
    from volcalc.volume import VolumeSettings, compute_volume

    z = np.full((100, 100), 100.0, np.float32)
    yy, xx = np.mgrid[0:100, 0:100]
    z += np.clip(5 - np.hypot(xx - 50, yy - 50) * 0.2, 0, None).astype(np.float32)
    p = str(tmp_path / "d.tif")
    with rasterio.open(p, "w", driver="GTiff", width=100, height=100, count=1, dtype="float32", crs=UTM,
                       transform=from_origin(500000, 4000050, 0.5, 0.5)) as ds:
        ds.write(z, 1)
    s = load_surface(p)
    poly = Point(500025, 4000025).buffer(15, 32)
    r = compute_volume(s, poly, VolumeSettings())
    rp = plan_export(s.crs, "EPSG:4326")
    out = str(tmp_path / "v.geojson")
    info = export(out, "geojson", [("Cone", poly, r)], s, contour_interval=1.0, rp=rp)
    gj = json.load(open(out))
    lon = gj["features"][0]["geometry"]["coordinates"][0][0][0]
    assert -75.01 < lon < -74.99 and gj["crs"]["properties"]["name"].endswith("4326") and info["contours"] > 0
    cj = json.load(open(str(tmp_path / "v_contours.geojson")))
    assert -75.01 < cj["features"][0]["geometry"]["coordinates"][0][0] < -74.99
    gp = str(tmp_path / "x.gpkg")
    assert export_polygons(gp, "gpkg", [poly], [{"name": "a"}], s.crs, rp, layer="exclusions") == 1
    import pyogrio

    assert CRS.from_user_input(pyogrio.read_info(gp, layer="exclusions")["crs"]).is_geographic
    dxf = str(tmp_path / "v.dxf")
    export(dxf, "dxf", [("Cone", poly, r)], s, contour_interval=1.0, rp=rp)
    lines = reprojected_lines([ContourLine(101.0, False, np.array([[500000.0, 4000000.0], [500010, 4000000]]))],
                              plan_export("EPSG:26918+5703", "EPSG:26918+6360"))
    assert lines[0].level == pytest.approx(101 / (1200 / 3937), rel=1e-6)


def test_point_cloud_export_writes_the_new_system(tmp_path):
    from pyproj import CRS

    from volcalc.pcedit import export_point_cloud

    rng = np.random.default_rng(0)
    hdr = laspy.LasHeader(point_format=1, version="1.4")
    hdr.scales, hdr.offsets = [0.001] * 3, [500000, 4000000, 0]
    hdr.add_crs(CRS.from_user_input(UTM))
    las = laspy.LasData(hdr)
    las.x = 500000 + rng.uniform(0, 50, 1000)
    las.y = 4000000 + rng.uniform(0, 50, 1000)
    las.z = rng.uniform(100, 105, 1000)
    las.classification = np.full(1000, 2, np.uint8)
    src, dst = str(tmp_path / "a.laz"), str(tmp_path / "b.laz")
    las.write(src)
    rp = plan_export(UTM, "EPSG:4326")
    n = export_point_cloud(src, dst, None, transform=transform_fn(rp), crs=rp.dst, z_changes=rp.changes_z)
    out = laspy.read(dst)
    assert n == 1000 and out.header.parse_crs().is_geographic
    assert np.all(np.abs(np.asarray(out.x) + 75) < 0.01) and np.allclose(out.z, las.z, atol=1e-3)
    assert np.array_equal(out.classification, las.classification)
