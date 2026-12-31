"""Surveyed points in another horizontal / vertical coordinate system (GCPs and checkpoints)."""
import os

import numpy as np
import pytest

from volcalc import vdatum as vd

US_FT = 1200 / 3937
N = -28.0  # geoid height of the stand-in geoid grid (metres)


@pytest.fixture
def fake_geoid(tmp_path):
    """A stand-in GEOID18 grid (constant geoid height N over the US) on PROJ's search path, removed again
    afterwards."""
    import pyproj.datadir as dd
    import rasterio
    from rasterio.transform import from_origin

    rows, cols = int(26 / 0.25) + 1, int(60 / 0.25) + 1
    path = tmp_path / "us_noaa_g2018u0.tif"
    with rasterio.open(path, "w", driver="GTiff", height=rows, width=cols, count=1, dtype="float32",
                       crs="EPSG:6318", transform=from_origin(-126.125, 50.125, 0.25, 0.25)) as ds:
        ds.write(np.full((rows, cols), N, np.float32), 1)
        ds.update_tags(TYPE="VERTICAL_OFFSET_GEOGRAPHIC_TO_VERTICAL")
    before = dd.get_data_dir()
    dd.append_data_dir(str(tmp_path))
    yield path
    dd.set_data_dir(before)


def _no_real_geoid():
    p = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:5703")
    return not p.ok


def test_units_only_when_both_on_the_same_datum():
    # NAVD88 US ft points onto a NAVD88 metre surface: no grid needed, just units
    p = vd.plan("EPSG:6427", "EPSG:6360", "EPSG:6427", "EPSG:5703")
    assert p.ok and p.mode == "full" and not p.operation.ballpark
    x, y, z = vd.apply(p, [444000.0], [220000.0], [1000.0])
    assert z[0] == pytest.approx(1000 * US_FT) and x[0] == pytest.approx(444000.0)
    # surface vertical datum not set: only units, with a note
    p = vd.plan(None, "EPSG:6360", "EPSG:6427", vd.UNKNOWN, surface_z_to_m=1.0)
    assert p.ok and p.mode == "units" and p.warnings
    assert vd.apply(p, [1.0], [2.0], [100.0])[2][0] == pytest.approx(100 * US_FT)
    # "same": file units -> surface units, horizontal reprojection only
    p = vd.plan("EPSG:6318", vd.SAME, "EPSG:6427", file_z_to_m=0.3048, surface_z_to_m=1.0)
    x, y, z = vd.apply(p, [-104.99], [39.74], [10.0])
    assert p.mode == "horizontal" and z[0] == pytest.approx(3.048) and 900000 < x[0] < 1000000


@pytest.mark.skipif(not _no_real_geoid(), reason="a real GEOID18 grid is installed here")
def test_missing_geoid_is_reported_not_guessed():
    p = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:5703")
    assert not p.ok and "us_noaa_g2018u0.tif" in p.missing_grids
    assert "not installed" in p.error
    with pytest.raises(ValueError):
        vd.apply(p, [-104.99], [39.74], [100.0])
    # the no-geoid ("ballpark") transformation is offered, flagged, and used only when chosen deliberately
    bp = next(o for o in p.operations if o.ballpark)
    assert bp.available and "no geoid correction" in bp.label()
    p2 = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:5703", operation=bp.description)
    assert p2.ok and p2.warnings


def test_ellipsoid_heights_to_navd88_with_geoid(fake_geoid):
    # GNSS lat/long + ellipsoidal heights -> state plane (m) + NAVD88: H = h - N
    p = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:5703")
    assert p.ok and not p.operation.ballpark and "us_noaa_g2018u0.tif" in p.operation.grids
    x, y, z = vd.apply(p, [-104.99, -105.0], [39.74, 39.75], [100.0, np.nan])
    assert z[0] == pytest.approx(100.0 - N) and np.isnan(z[1])
    # ellipsoidal heights in US feet onto a NAVD88 US ft surface
    p = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:6360", file_z_to_m=US_FT, surface_z_to_m=US_FT)
    assert vd.apply(p, [-104.99], [39.74], [100.0])[2][0] == pytest.approx((100 * US_FT - N) / US_FT)
    # and back: NAVD88 points onto a surface in ellipsoidal heights, plus an extra offset
    p = vd.plan("EPSG:6427", "EPSG:5703", "EPSG:6427", vd.ELLIPSOID, z_offset=0.05)
    assert vd.apply(p, [444000.0], [220000.0], [128.0])[2][0] == pytest.approx(128.0 + N + 0.05)
    # a compound surface CRS carries its own vertical datum
    p = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427+5703")
    assert p.ok and vd.apply(p, [-104.99], [39.74], [100.0])[2][0] == pytest.approx(100.0 - N)


def test_grid_added_during_the_session_is_found(tmp_path, monkeypatch):
    """PROJ remembers a missing grid; adding one must make it look again."""
    import pyproj.datadir as dd

    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setattr(vd, "grid_directory", lambda: str(user))
    before = dd.get_data_dir()
    try:
        dd.append_data_dir(str(user))
        if vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:5703").ok:
            pytest.skip("a real GEOID18 grid is installed here")
        src = tmp_path / "dl" / "us_noaa_g2018u0.tif"
        src.parent.mkdir()
        import rasterio
        from rasterio.transform import from_origin

        with rasterio.open(src, "w", driver="GTiff", height=41, width=41, count=1, dtype="float32", crs="EPSG:6318",
                           transform=from_origin(-110.125, 45.125, 0.25, 0.25)) as ds:
            ds.write(np.full((41, 41), N, np.float32), 1)
        vd.add_grid_file(str(src))
        assert os.path.exists(user / "us_noaa_g2018u0.tif")
        p = vd.plan("EPSG:6318", vd.ELLIPSOID, "EPSG:6427", "EPSG:5703")
        assert p.ok and vd.apply(p, [-104.99], [39.74], [100.0])[2][0] == pytest.approx(100.0 - N)
    finally:
        dd.set_data_dir(before)


def test_bad_vertical_choice():
    with pytest.raises(ValueError):
        vd.vertical_spec("EPSG:6427")  # a projected CRS, not a vertical datum
    assert vd.vertical_spec("6360").name.startswith("NAVD88")


def _surface_sp(z=150.0):
    from affine import Affine
    from pyproj import CRS

    from volcalc.surface import Surface

    # 200 m x 200 m around lon -104.99, lat 39.74 (state plane, metres)
    from pyproj import Transformer

    x0, y0 = Transformer.from_crs("EPSG:6318", "EPSG:6427", always_xy=True).transform(-104.99, 39.74)
    zz = np.full((200, 200), z)
    return Surface(zz, Affine(1.0, 0, x0 - 100, 0, -1.0, y0 + 100), CRS.from_epsg(6427))


def test_import_dialog_gnss_points(fake_geoid, tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.accuracy import ROLE_CONTROL, AccuracySettings
    from volcalc.gui.accuracy_dialog import PointImportDialog, _set_vertical
    from volcalc.units import units_from_crs

    QApplication.instance() or QApplication([])
    s = _surface_sp(150.0)
    f = tmp_path / "gnss.csv"
    # latitude/longitude with ellipsoidal heights: on the surface, h = H + N
    f.write_text("name,lat,lon,h,code\nG1,39.74,-104.99,122.0,GCP\nG2,39.7402,-104.9899,122.1,GCP\n")
    st = AccuracySettings()
    dlg = PointImportDialog(s, units_from_crs(s.crs), settings=st)
    dlg.path.setText(str(f))
    dlg.crs.setText("6318")
    _set_vertical(dlg.vcrs, vd.ELLIPSOID)
    dlg.role.setCurrentIndex(dlg.role.findData(ROLE_CONTROL))
    # surface vertical datum not set yet: ellipsoidal heights can't be placed -> warning, units only
    dlg._parse()
    assert "geoid height" in dlg.preview.text()
    _set_vertical(dlg.svcrs, "EPSG:5703")
    dlg._parse()
    assert dlg.plan.ok and dlg.g3.isVisibleTo(dlg) and len(dlg.points) == 2
    assert dlg.points[0].z == pytest.approx(122.0 - N) and dlg.points[1].z == pytest.approx(122.1 - N)
    assert all(p.role == ROLE_CONTROL for p in dlg.points)
    assert "Median surface − point: -0.050" in dlg.preview.text()  # G2 is 0.1 m high
    dlg.store_settings(st)
    assert st.points_crs == "6318" and st.points_vcrs == "ellipsoid" and st.surface_vcrs == "EPSG:5703"
    assert "NAVD88" in st.datum_note and st.vertical_op
    # the next import starts from the same choices
    dlg2 = PointImportDialog(s, units_from_crs(s.crs), settings=AccuracySettings.from_dict(vars(st)))
    dlg2.path.setText(str(f))
    dlg2._parse()
    assert dlg2.points and dlg2.points[0].z == pytest.approx(122.0 - N)


def test_import_dialog_flags_a_datum_mismatch(tmp_path):
    """Points 28 m off the surface: the preview warns about the datum."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from volcalc.gui.accuracy_dialog import PointImportDialog
    from volcalc.units import units_from_crs

    QApplication.instance() or QApplication([])
    s = _surface_sp(150.0)
    (x0, y0) = (s.bounds[0] + 50, s.bounds[1] + 50)
    f = tmp_path / "p.csv"
    f.write_text(f"P1,{y0:.3f},{x0:.3f},122.0,CP\n")
    dlg = PointImportDialog(s, units_from_crs(s.crs))
    dlg.path.setText(str(f))
    dlg._parse()
    assert dlg.points and "check the vertical datums" in dlg.preview.text()
