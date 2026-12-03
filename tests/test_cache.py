"""Processed-surface cache tests. Run: pytest -q tests"""
import os
import shutil
import time

import numpy as np
import pytest

import volcalc.synthetic as ms
from volcalc import VolumeSettings, compute_volume, load_surface
from volcalc.cache import (cache_path_for, fingerprint, load_surface_cache, save_surface_cache, usable_cache)
from volcalc.io_vector import read_polygons
from volcalc.surface import fill_voids

KW = {"resolution": 0.5, "statistic": "mean", "exclude_classes": [7, 18], "include_classes": None,
      "fill_gaps": True}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    d = tmp_path_factory.mktemp("cache_site")
    ms.main(str(d))
    return d


def test_roundtrip_and_volumes(site, tmp_path):
    src = tmp_path / "piles.laz"
    shutil.copy(site / "synthetic_piles.laz", src)
    surf = load_surface(str(src), **KW)
    proj = str(tmp_path / "site.vcproj")
    fp = fingerprint(str(src), KW)
    size = save_surface_cache(cache_path_for(proj), surf, fp)
    assert size > 0
    c = load_surface_cache(cache_path_for(proj))
    finite = np.isfinite(surf.z)
    assert np.array_equal(finite, np.isfinite(c.z))
    assert np.nanmax(np.abs(c.z - surf.z)) < 1e-4  # float32 offsets
    assert tuple(c.transform) == tuple(surf.transform) and c.crs.equals(surf.crs) and c.kind == "pointcloud"
    assert c.info["filled_cells"] == surf.info["filled_cells"] and c.info["from_cache"].endswith(".vccache")
    assert np.allclose(c.display_xyz, surf.display_xyz, atol=1e-2) and np.array_equal(c.display_rgb, surf.display_rgb)
    for name, poly, _ in read_polygons(str(site / "synthetic_polygons.geojson"), surf.crs):
        a = compute_volume(surf, poly, VolumeSettings(perimeter_sampling="densified"))
        b = compute_volume(c, poly, VolumeSettings(perimeter_sampling="densified"))
        assert b.net == pytest.approx(a.net, rel=1e-6, abs=1e-3), name

    # usable while it matches
    assert usable_cache(proj, str(src), KW)[0] is not None
    # not usable when load options change
    assert usable_cache(proj, str(src), {**KW, "resolution": 0.25}) == (None, "load options changed")
    # not usable when the surface file changes
    time.sleep(0.01)
    os.utime(src, None)
    assert usable_cache(proj, str(src), KW) == (None, "surface file changed")
    # usable when the surface file is gone (cache is all there is)
    os.remove(src)
    cp, reason = usable_cache(proj, str(src), KW)
    assert cp and "not found" in reason


def test_gap_fill_progress_and_accuracy():
    rng = np.random.default_rng(3)
    y, x = np.mgrid[0:400, 0:400].astype(float)
    truth = 100 + 0.05 * x - 0.02 * y  # plane: linear filling must be exact
    z = truth.copy()
    z[rng.random(z.shape) < 0.2] = np.nan
    z[150:190, 200:260] = np.nan  # a large dropout
    for edge in (np.s_[0, :], np.s_[-1, :], np.s_[:, 0], np.s_[:, -1]):
        z[edge] = truth[edge]  # keep the border valid so every gap is enclosed (as in the loader)
    calls = []
    out, n = fill_voids(z, progress=lambda m, f: calls.append(f))
    assert n == int(np.isnan(z).sum())
    assert np.nanmax(np.abs(out - truth)) < 1e-9
    assert calls and calls[-1] == pytest.approx(1.0) and all(a <= b for a, b in zip(calls, calls[1:]))
