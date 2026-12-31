"""The faster loading paths give the same results as the plain ones: the voxel table, the first read kept for
cleanup loads, the class lookup and the per-cell gap filling. Run: pytest -q tests"""
import os

import numpy as np
import pytest

from volcalc import surface as S
from volcalc.cleanup import Voxels

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "sample_data", "synthetic_piles.laz")


def test_voxel_table_matches_search():
    rng = np.random.default_rng(0)
    n = 200_000
    x, y = rng.uniform(0, 100, n), rng.uniform(0, 80, n)
    z = 10 + rng.normal(0, 2, n)
    z[:50] += 40  # a few isolated points high up
    a = Voxels(0.0, 80.0, 0.5, float(z.min()), 1.0, 161, 201)
    b = Voxels(0.0, 80.0, 0.5, float(z.min()), 1.0, 161, 201)
    for v in (a, b):
        v.add(x, y, z)
        v.finish()
    b._dense = None  # the searched lookup
    assert a._dense is not None
    assert np.array_equal(a.isolated(x, y, z), b.isolated(x, y, z))
    q = np.array([-5, 0, 3, 10**9], np.int64)
    assert np.array_equal(a._lookup(q), b._lookup(q))


@pytest.mark.skipif(not os.path.exists(SAMPLE), reason="no sample data")
def test_cleanup_load_kept_read_matches_two_reads(monkeypatch):
    kw = dict(cleanup={"noise": True, "ground": True}, chunk_size=200_000)
    monkeypatch.setattr(S, "KEEP_POINTS_SHARE", 0.0)  # read the file twice
    twice = S.load_surface(SAMPLE, **kw)
    monkeypatch.setattr(S, "KEEP_POINTS_SHARE", 1e9)
    monkeypatch.setattr(S, "_available_memory", lambda: 10**12)  # keep the first read
    once = S.load_surface(SAMPLE, **kw)
    assert np.array_equal(twice.z, once.z, equal_nan=True)
    assert np.array_equal(twice.removed_mask, once.removed_mask)
    assert twice.info == once.info
    assert np.array_equal(twice.display_index, once.display_index)


def test_class_lookup():
    cls = np.array([0, 2, 7, 18, 255], np.uint8)
    lut = S._class_lut({7, 18})
    assert list(S._in_classes(cls, {7, 18}, lut)) == [False, False, True, True, False]
    assert S._class_lut({300}) is None
    assert list(S._in_classes(cls.astype(int), {7}, S._class_lut({7}))) == [False, False, True, False, False]


def test_single_cell_gaps_are_the_neighbour_mean():
    yy, xx = np.mgrid[0:40, 0:50]
    z = (0.3 * xx + 0.2 * yy).astype(float)  # a plane: filled exactly
    z[10, 10] = z[0, 5] = z[20, 30] = np.nan  # interior and edge cells (a corner has no opposite pair)
    out, n = S.fill_voids(z)
    assert n == 3 and np.allclose(out, 0.3 * xx + 0.2 * yy)
    z32 = z.astype(np.float32)
    out32, _ = S.fill_voids(z32)
    assert out32.dtype == np.float32 and np.allclose(out32, 0.3 * xx + 0.2 * yy, atol=1e-4)
