"""Project file round-trip tests. Run: pytest -q tests"""
import json
import os
import shutil

import pytest
from shapely.geometry import Polygon

import volcalc.synthetic as ms
from volcalc import BaseMethod, VolumeSettings, compute_volume, load_surface
from volcalc.project import (Project, ProjectVolume, changed_since_save, load_project, result_record,
                             save_project, settings_from_dict, settings_to_dict)


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    d = tmp_path_factory.mktemp("site")
    ms.main(str(d))
    return d


def _cone_poly():
    import math

    return Polygon([(ms.CONE["cx"] + 46 * math.cos(t), ms.CONE["cy"] + 46 * math.sin(t))
                    for t in [i * 2 * math.pi / 9 for i in range(9)]])


def test_settings_roundtrip():
    s = VolumeSettings(base=BaseMethod.CUSTOM, custom_z=612.5, perimeter_sampling="densified",
                       densify_spacing=1.5, vertex_z_radius=0.75, sigma_z=0.1, z_unit="usft", fill_voids=False)
    d = settings_to_dict(s)
    json.dumps(d)  # must be JSON-serialisable
    assert settings_from_dict(d) == s
    # unknown keys / bad base value from a hand-edited or future file are ignored
    assert settings_from_dict({"base": "nonsense", "foo": 1}).base == BaseMethod.TRIANGULATED


def test_project_roundtrip_and_relocation(site, tmp_path):
    surf_path = str(site / "synthetic_piles.laz")
    kwargs = {"resolution": 0.5, "statistic": "median", "exclude_classes": [7, 18], "include_classes": None,
              "fill_gaps": True}
    surf = load_surface(surf_path, **kwargs)
    poly = _cone_poly()
    st = VolumeSettings(base=BaseMethod.FIT_PLANE, perimeter_sampling="densified")
    r = compute_volume(surf, poly, st, name="Cone pile")
    proj_dir = tmp_path / "job"
    proj_dir.mkdir()
    shutil.copy(surf_path, proj_dir / "piles.laz")
    pfile = proj_dir / "site.vcproj"
    vols = [ProjectVolume("Cone pile", poly, st, {"terrain_color": "#ff0000"}, True, result_record(r)),
            ProjectVolume("Hidden one", Polygon([(0, 0), (1, 0), (1, 1)]), VolumeSettings(), {}, False, None)]
    save_project(str(pfile), Project(surface_path=str(proj_dir / "piles.laz"), surface_kwargs=kwargs,
                                     volumes=vols, view={"tilt": 40, "tilt_locked": False}))

    p = load_project(str(pfile))
    assert os.path.samefile(p.surface_path, proj_dir / "piles.laz")
    assert p.surface_kwargs == kwargs
    assert [v.name for v in p.volumes] == ["Cone pile", "Hidden one"]
    assert p.volumes[0].settings == st and p.volumes[1].visible is False
    assert p.volumes[0].polygon.equals(poly)
    assert p.volumes[0].display["terrain_color"] == "#ff0000"
    assert p.view == {"tilt": 40, "tilt_locked": False}

    # move the whole folder: the surface is found through the relative path
    moved = tmp_path / "moved_job"
    shutil.move(str(proj_dir), moved)
    p2 = load_project(str(moved / "site.vcproj"))
    assert p2.surface_path and os.path.samefile(p2.surface_path, moved / "piles.laz")

    # recomputing from the reopened project gives the same volume -> no change reported
    s2 = load_surface(p2.surface_path, **p2.surface_kwargs)
    r2 = compute_volume(s2, p2.volumes[0].polygon, p2.volumes[0].settings, name=p2.volumes[0].name)
    assert changed_since_save(p2.volumes[0], r2) is None
    # a different surface (the DEM) is reported as a change
    r3 = compute_volume(load_surface(str(site / "synthetic_dem.tif")), p2.volumes[0].polygon,
                        VolumeSettings(base=BaseMethod.LOWEST))
    assert "net was" in changed_since_save(p2.volumes[0], r3)


def test_missing_surface_and_bad_files(tmp_path):
    pfile = tmp_path / "x.vcproj"
    save_project(str(pfile), Project(surface_path=str(tmp_path / "gone.laz"), surface_kwargs={"resolution": 1.0}))
    p = load_project(str(pfile))
    assert p.surface_path is None and p.surface_stored_path.endswith("gone.laz")
    (tmp_path / "not.vcproj").write_text(json.dumps({"hello": 1}))
    with pytest.raises(ValueError):
        load_project(str(tmp_path / "not.vcproj"))
    # no leftover temp files from the atomic save
    assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []
