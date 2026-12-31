"""Point cloud editing: cut, crop and reclassify points inside an outline, written to a new file.
Run: pytest -q tests"""
import os

import laspy
import numpy as np
import pytest

from volcalc import load_surface
from volcalc.pcedit import (Selection, box_polygon, census, class_name, edit_point_cloud, next_edit_name)


def _cloud(path, fmt=3, n=40_000, seed=3):
    """Flat ground at z=100 over 0-100 x 0-100 (class 2) with a 10 x 10 block of class-1 points 5 m up at
    40-50, 40-50 (a 'machine')."""
    rng = np.random.default_rng(seed)
    x = rng.uniform(0, 100, n)
    y = rng.uniform(0, 100, n)
    z = np.full(n, 100.0) + rng.normal(0, 0.01, n)
    cls = np.full(n, 2, np.uint8)
    m = 2_000
    bx = rng.uniform(40, 50, m)
    by = rng.uniform(40, 50, m)
    bz = rng.uniform(103, 105, m)
    hdr = laspy.LasHeader(point_format=fmt, version="1.4" if fmt >= 6 else "1.2")
    hdr.scales = [0.001] * 3
    hdr.offsets = [0, 0, 0]
    las = laspy.LasData(hdr)
    las.x = np.r_[x, bx]
    las.y = np.r_[y, by]
    las.z = np.r_[z, bz]
    las.classification = np.r_[cls, np.ones(m, np.uint8)]
    las.intensity = np.arange(n + m) % 65535
    las.write(path)
    return n, m


def test_next_edit_name(tmp_path):
    p = tmp_path / "site.laz"
    p.write_bytes(b"")
    assert next_edit_name(str(p)) == str(tmp_path / "site_edit1.laz")
    (tmp_path / "site_edit1.laz").write_bytes(b"")
    assert next_edit_name(str(p)) == str(tmp_path / "site_edit2.laz")
    assert next_edit_name(str(tmp_path / "site_edit1.laz")) == str(tmp_path / "site_edit2.laz")
    assert next_edit_name(str(tmp_path / "a_edit9.las")).endswith("a_edit10.las")


def test_census_counts_by_class_and_elevation(tmp_path):
    src = str(tmp_path / "c.laz")
    n, m = _cloud(src)
    c = census(src, box_polygon(38, 38, 52, 52))
    assert c.total == n + m
    assert c.by_class[1] == m
    assert abs(c.by_class[2] - n * 14 * 14 / 1e4) < 0.15 * n * 196 / 1e4
    assert c.count() == c.inside
    assert c.count(classes=[1]) == m
    assert c.count(zmin=102) == m  # elevation limit from the kept z values, no second pass
    assert c.zrange[1] <= 105.001
    assert census(src).inside == n + m


@pytest.mark.parametrize("fmt", [3, 6])
def test_cut_crop_classify(tmp_path, fmt):
    src = str(tmp_path / "c.laz")
    n, m = _cloud(src, fmt=fmt)
    sel = Selection(polygon=box_polygon(39, 39, 51, 51), zmin=102)  # the machine only, not the ground under it

    cut = edit_point_cloud(src, next_edit_name(src), sel, "cut")
    assert os.path.basename(cut.path) == "c_edit1.laz"
    assert cut.selected == m and cut.written == n
    las = laspy.read(cut.path)
    assert len(las.points) == n and las.header.point_format.id == fmt
    assert (np.asarray(las.classification) == 2).all()
    assert float(las.z.max()) < 101
    assert las.header.point_count == n  # header counts and bounds rewritten
    assert las.header.maxs[2] < 101

    crop = edit_point_cloud(src, next_edit_name(src), sel, "crop")
    assert os.path.basename(crop.path) == "c_edit2.laz"
    assert crop.written == m

    cl = edit_point_cloud(src, next_edit_name(src), sel, "classify", new_class=7)
    las = laspy.read(cl.path)
    assert len(las.points) == n + m
    assert int((np.asarray(las.classification) == 7).sum()) == m
    assert np.array_equal(np.asarray(las.intensity), np.arange(n + m) % 65535)  # other attributes untouched
    assert "class 7" in cl.summary and class_name(7) in cl.summary
    assert laspy.read(src).header.point_count == n + m  # the original is unchanged


def test_edit_guards(tmp_path):
    src = str(tmp_path / "c.laz")
    _cloud(src)
    with pytest.raises(ValueError):
        edit_point_cloud(src, src, Selection(), "cut")
    with pytest.raises(ValueError):  # would leave nothing
        edit_point_cloud(src, str(tmp_path / "x.laz"), Selection(), "cut")
    assert not os.path.exists(tmp_path / "x.laz")
    assert not [f for f in os.listdir(tmp_path) if "partial" in f]
    with pytest.raises(ValueError):  # class too big for point format 3
        edit_point_cloud(src, str(tmp_path / "y.laz"), Selection(), "classify", new_class=40)
    with pytest.raises(ValueError):
        Selection(polygon=[[0, 0], [1, 1]])


def test_cut_then_regrid_removes_the_bump(tmp_path):
    src = str(tmp_path / "c.laz")
    _cloud(src)
    before = load_surface(src, resolution=1.0, exclude_classes=())
    out = edit_point_cloud(src, str(tmp_path / "c_edit1.laz"), Selection(polygon=box_polygon(39, 39, 51, 51),
                                                                         zmin=102), "cut")
    after = load_surface(out.path, resolution=1.0, exclude_classes=())
    assert np.nanmax(before.z) > 103
    assert np.nanmax(after.z) < 101


def test_cli_edit_points(tmp_path, capsys):
    import json

    from volcalc.cli import main

    src = str(tmp_path / "c.laz")
    n, m = _cloud(src)
    gj = tmp_path / "area.geojson"
    gj.write_text(json.dumps({"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {},
                  "geometry": {"type": "Polygon", "coordinates": [[[39, 39], [51, 39], [51, 51], [39, 51],
                                                                    [39, 39]]]}}]}))
    main(["edit-points", src, "--polygons", str(gj), "--zmin", "102", "-q"])
    out = capsys.readouterr().out
    assert f"Deleted {m:,}" in out and "c_edit1.laz" in out
    assert laspy.read(str(tmp_path / "c_edit1.laz")).header.point_count == n
    main(["edit-points", src, "--box", "39,39,51,51", "--classes", "1", "--action", "classify", "--class", "18",
          "--out", str(tmp_path / "k.laz"), "-q"])
    las = laspy.read(str(tmp_path / "k.laz"))
    assert int((np.asarray(las.classification) == 18).sum()) == m  # only the class-1 points in the box


# ---------------------------------------------------------------- edits kept with the project
def _top_down(cx, cy, half, origin):
    """A ScreenRegion matrix of an orthographic camera looking straight down at (cx, cy), half-width `half`."""
    m = np.eye(4)
    m[0, 0] = m[1, 1] = 1 / half
    m[0, 3] = -(cx - origin[0]) / half
    m[1, 3] = -(cy - origin[1]) / half
    m[2, 2] = -0.01
    return m


def test_screen_region_selects_through_the_depth(tmp_path):
    from volcalc.pcedit import ScreenRegion, select_indices

    src = str(tmp_path / "c.laz")
    n, m = _cloud(src)
    origin = np.array([50.0, 50.0, 100.0])
    # a 100 x 100 px view of 0..100 x 0..100; a square on the screen over 40..50 x 40..50
    reg = ScreenRegion(_top_down(50, 50, 50, origin), origin, (100, 100), (0, 0),
                       [[40, 40], [50, 40], [50, 50], [40, 50]])
    idx = select_indices(src, Selection(region=reg))
    las = laspy.read(src)
    x, y = np.asarray(las.x)[idx], np.asarray(las.y)[idx]
    assert ((x >= 39.9) & (x <= 50.1) & (y >= 39.9) & (y <= 50.1)).all()
    assert m < len(idx) < m + 0.02 * n  # the machine and the ground under it
    shifted = Selection(region=reg, to_scene=lambda x, y, z: (x + 30, y, z))  # file 30 m west of the site
    idx2 = select_indices(src, shifted)
    x2 = np.asarray(las.x)[idx2]
    assert ((x2 >= 9.9) & (x2 <= 20.1)).all()


def test_point_edits_apply_undo_save_and_export(tmp_path):
    from volcalc.pcedit import PointEdits, apply_display, export_point_cloud, merge_census, point_count, \
        select_indices

    src = str(tmp_path / "c.laz")
    n, m = _cloud(src)
    total = point_count(src)
    pe = PointEdits(src, total)
    assert pe.empty
    s0 = pe.state()
    assert pe.state() is s0  # shared while unchanged (undo snapshots)
    machine = select_indices(src, Selection(polygon=box_polygon(39, 39, 51, 51), zmin=102))
    assert len(machine) == m
    rec = pe.delete(machine)
    assert pe.n_deleted == m and pe.state() is not s0
    d1 = pe.digest()
    # read with the edits: the bump is gone; the display hides the deleted points
    surf = load_surface(src, resolution=1.0, exclude_classes=[], edits=pe)
    assert np.nanmax(surf.z) < 101 and surf.info["points_deleted"] == m
    assert len(surf.display_index) == total - m
    ground = select_indices(src, Selection(polygon=box_polygon(0, 0, 10, 10)), pe)
    pe.set_class(ground, 7)
    plain = load_surface(src, resolution=1.0, exclude_classes=[])
    assert apply_display(plain, pe)
    assert len(plain.display_xyz) == total - m and (plain.display_class == 7).sum() == len(ground)
    pe.undo(rec)
    assert pe.n_deleted == 0
    apply_display(plain, pe)
    assert len(plain.display_xyz) == total  # the points as read come back
    pe.set_state(s0)
    assert pe.empty
    pe.delete(machine)
    assert pe.digest() == d1
    path = str(tmp_path / "e" / "c.npz")
    pe.save(path)
    back = PointEdits.load(path, src)
    assert back.n_deleted == m and back.digest() == d1
    out = str(tmp_path / "c_clean.laz")
    assert export_point_cloud(src, out, back) == total - m
    assert laspy.read(out).z.max() < 101
    with pytest.raises(ValueError):
        export_point_cloud(src, src, back)
    a = census(src, box_polygon(39, 39, 51, 51), edits=back)
    b = census(src, box_polygon(0, 0, 10, 10))
    c = merge_census([a, b])
    assert c.inside == a.inside + b.inside and c.total == a.total + b.total and a.inside < m


def test_colours_written_only_into_a_copy(tmp_path):
    """The orthophoto colours points on screen only; Colorize writes them into a copy (the point format gains RGB
    if it has none), with the edits; points it doesn't cover keep theirs."""
    from affine import Affine

    from volcalc.ortho import sample_points
    from volcalc.pcedit import PointEdits, export_point_cloud

    src = str(tmp_path / "c.laz")
    n, m = _cloud(src, fmt=1)
    las = laspy.read(src)
    assert "red" not in list(las.point_format.dimension_names)
    img = np.zeros((50, 100, 4), np.uint8)  # 0..100 x 50..100 (the north half), 1 px = 1 m
    img[..., 0], img[..., 3] = 200, 255
    tr = Affine(1, 0, 0, 0, -1, 100)
    rgb, cov = sample_points(img, tr, [10, 10, 150], [90, 20, 90])
    assert cov.tolist() == [True, False, False] and rgb[0].tolist() == [200, 0, 0]
    total = len(las.points)
    pe = PointEdits(src, total)
    pe.delete(np.arange(10))
    out = str(tmp_path / "c_rgb.laz")
    k = export_point_cloud(src, out, pe, colour=lambda x, y, z: sample_points(img, tr, x, y))
    got = laspy.read(out)
    assert k == total - 10 and len(got.points) == total - 10 and got.header.point_format.id == 3
    assert got.header.parse_crs() == las.header.parse_crs()
    x, y, red = np.asarray(got.x), np.asarray(got.y), np.asarray(got.red)
    assert (red[(y > 50.01) & (x < 99.99)] == 200 * 257).all() and (red[y < 49.99] == 0).all()
    assert np.allclose(np.asarray(got.z), np.asarray(las.z)[10:]) and laspy.read(src).header.point_format.id == \
        las.header.point_format.id  # the original is unchanged
