"""VolCalc project files (.vcproj): one or more sites, each with a surface reference + load options,
volumes and settings; plus project-wide view and report settings.

A project is plain, human-readable JSON. It references surface files instead of embedding them.
Each path is stored both relative to the project file (so a project folder can be moved or
shared) and absolute (fallback). Volumes are recomputed on open; the last computed numbers are
stored too, as a record of what was reported and to detect that the surface data has changed.

Format version 2 holds a list of sites. Version 1 files (a single surface) open as one site.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Optional

from shapely.geometry import Polygon

from .base import BaseMethod
from .volume import VolumeSettings

PROJECT_EXT = ".vcproj"
FORMAT = "volcalc-project"
VERSION = 2


# ---------------------------------------------------------------------- (de)serialisation helpers
def settings_to_dict(s: VolumeSettings) -> dict:
    return {f.name: (getattr(s, f.name).value if isinstance(getattr(s, f.name), BaseMethod) else getattr(s, f.name))
            for f in fields(s)}


def settings_from_dict(d: Optional[dict]) -> VolumeSettings:
    d = d or {}
    known = {f.name for f in fields(VolumeSettings)}
    kw = {k: v for k, v in d.items() if k in known}
    if kw.get("base") not in [m.value for m in BaseMethod]:
        kw.pop("base", None)
    return VolumeSettings(**kw)


def polygon_to_coords(poly: Polygon) -> list:
    return [list(map(float, c)) for c in poly.exterior.coords]


def polygon_from_coords(coords) -> Polygon:
    return Polygon([tuple(c) for c in coords])


def result_record(r) -> dict:
    """Compact record of a computed result (stored for reference, not used for display)."""
    return {"cut": r.cut, "fill": r.fill, "net": r.net, "net_yd3": r.net_conv["yd3"], "net_m3": r.net_conv["m3"],
            "net_usft3": r.net_conv["usft3"],
            "polygon_area": r.polygon_area, "base_label": r.base_label, "volume_unit": r.units["volume_label"],
            "computed": datetime.now(timezone.utc).isoformat(timespec="seconds")}


# ---------------------------------------------------------------------- data model
@dataclass
class ProjectVolume:
    name: str
    polygon: Polygon
    settings: VolumeSettings = field(default_factory=VolumeSettings)
    display: dict = field(default_factory=dict)
    visible: bool = True
    last_result: Optional[dict] = None


@dataclass
class Site:
    """One surface (point cloud or DEM) and the volumes measured on it."""
    name: str = "Site 1"
    surface_path: Optional[str] = None  # resolved absolute path (None if not found on load)
    surface_stored_path: Optional[str] = None  # absolute path as written in the file
    surface_kwargs: dict = field(default_factory=dict)
    crs_wkt: Optional[str] = None
    volumes: list = field(default_factory=list)
    view: dict = field(default_factory=dict)  # map extent, selected volume
    notes: str = ""
    cache_key: str = ""  # names this site's processed-surface cache ("" = <project>.vccache)
    accuracy: dict = field(default_factory=dict)  # checkpoints, marks and settings (see volcalc.accuracy)
    exclusions: list = field(default_factory=list)  # ExclusionArea: equipment etc. removed from the surface
    sections: list = field(default_factory=list)  # Section: cross-section lines
    ortho_path: Optional[str] = None  # orthophoto (resolved absolute path; None if not set or not found)
    ortho_stored_path: Optional[str] = None  # as written in the file
    ortho_options: dict = field(default_factory=dict)  # ortho.OrthoOptions.to_dict(): defined CRS, shift...
    surface_models: list = field(default_factory=list)  # models.SurfaceModel: extra DEMs / DSMs
    volume_surface: str = ""  # legacy: projects before 0.9 could compute volumes from a model (see _load_site)
    changes: list = field(default_factory=list)  # models.Change: surface comparisons
    surface_name: str = ""  # the ★ dataset's name ("" = its file name)
    point_edits: dict = field(default_factory=dict)  # abs point cloud path -> pcedit.PointEdits (kept beside)
    notices: list = field(default_factory=list)  # problems met reading the project (shown when it opens)


_SITE_FIELDS = ("surface_path", "surface_stored_path", "surface_kwargs", "crs_wkt", "volumes")


class Project:
    """sites: list of Site. The single-surface attributes (surface_path, volumes, …) still work and refer
    to the first site, so single-site code and older callers are unaffected."""

    def __init__(self, sites: Optional[list] = None, view: Optional[dict] = None, notes: str = "",
                 saved_with: Optional[str] = None, active_site: int = 0, **single_site):
        unknown = set(single_site) - set(_SITE_FIELDS)
        if unknown:
            raise TypeError(f"Unknown Project arguments: {sorted(unknown)}")
        if sites is None:
            sites = [Site(**single_site)]
        elif single_site:
            raise TypeError("Give either sites=[...] or single-surface arguments, not both")
        self.sites = list(sites)
        self.view = dict(view or {})
        self.notes = notes
        self.saved_with = saved_with
        self.active_site = active_site

    def __getattr__(self, name):  # single-site compatibility (reads)
        if name in _SITE_FIELDS:
            sites = self.__dict__.get("sites") or [Site()]
            return getattr(sites[0], name)
        raise AttributeError(name)

    def __setattr__(self, name, value):  # single-site compatibility (writes)
        if name in _SITE_FIELDS:
            if not self.sites:
                self.sites.append(Site())
            setattr(self.sites[0], name, value)
        else:
            super().__setattr__(name, value)

    def site(self, name: str) -> Site:
        for s in self.sites:
            if s.name.casefold() == name.casefold():
                return s
        raise KeyError(f"No site named “{name}”. Sites: {', '.join(s.name for s in self.sites)}")


def _surface_doc(site: Site, proj_dir: str) -> Optional[dict]:
    if not site.surface_path:
        return None
    abs_p = os.path.abspath(site.surface_path)
    try:
        rel = os.path.relpath(abs_p, proj_dir)
    except ValueError:  # different drive on Windows
        rel = None
    return {"path": abs_p, "relative_path": rel, "load_options": site.surface_kwargs, "crs_wkt": site.crs_wkt}


def _file_doc(path: str, proj_dir: str) -> dict:
    abs_p = os.path.abspath(path)
    try:
        rel = os.path.relpath(abs_p, proj_dir)
    except ValueError:  # different drive on Windows
        rel = None
    return {"path": abs_p, "relative_path": rel}


def _find_file(doc: dict, proj_dir: str) -> Optional[str]:
    """The file a {"path", "relative_path"} entry refers to: relative to the project first, then the absolute
    path, then the same name next to the project."""
    candidates = []
    if doc.get("relative_path"):
        candidates.append(os.path.normpath(os.path.join(proj_dir, doc["relative_path"])))
    if doc.get("path"):
        candidates += [doc["path"], os.path.join(proj_dir, os.path.basename(doc["path"]))]
    return next((c for c in candidates if os.path.exists(c)), None)


def _volumes_doc(volumes) -> list:
    return [{"name": v.name, "visible": v.visible, "polygon": polygon_to_coords(v.polygon),
             "settings": settings_to_dict(v.settings), "display": v.display,
             "last_result": v.last_result} for v in volumes]


def edits_folder(path: str) -> str:
    """Where a project keeps its point clouds' edits: <project name>_edits beside it."""
    return os.path.splitext(os.path.abspath(path))[0] + "_edits"


def _save_edits(path: str, project: Project) -> list:
    """Write each site's point edits (one .npz per point cloud) and return their entries per site. Files in the
    folder that no longer belong to an edit are removed."""
    folder = edits_folder(path)
    proj_dir = os.path.dirname(os.path.abspath(path))
    out, used = [], set()
    for i, st in enumerate(project.sites):
        entries = []
        for cloud, pe in sorted((st.point_edits or {}).items()):
            if pe is None or pe.empty:
                continue
            stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", os.path.splitext(os.path.basename(cloud))[0]) or "cloud"
            name = f"{st.cache_key or f'site{i + 1}'}_{stem}.npz"
            n = 2
            while name in used:
                name = f"{os.path.splitext(name)[0]}_{n}.npz"
                n += 1
            used.add(name)
            pe.save(os.path.join(folder, name))
            entries.append(dict(_file_doc(cloud, proj_dir), edits=os.path.basename(folder) + "/" + name,
                                points=int(pe.n), digest=pe.digest()))
        out.append(entries)
    if os.path.isdir(folder):
        for f in os.listdir(folder):
            if f.endswith(".npz") and f not in used:
                try:
                    os.remove(os.path.join(folder, f))
                except OSError:
                    pass
        try:
            if not os.listdir(folder):
                os.rmdir(folder)
        except OSError:
            pass
    return out


def _load_edits(st: Site, entries, proj_dir: str) -> None:
    from .pcedit import PointEdits, point_count

    for d in entries or []:
        if not isinstance(d, dict) or not d.get("edits"):
            continue
        cloud = _find_file(d, proj_dir)
        npz = os.path.normpath(os.path.join(proj_dir, d["edits"]))
        name = os.path.basename(d.get("path") or "")
        if cloud is None:
            st.notices.append(f"{name}: point cloud not found, so its point edits weren't applied.")
            continue
        if not os.path.exists(npz):
            st.notices.append(f"{name}: the file with its point edits is missing ({d['edits']}).")
            continue
        try:
            pe = PointEdits.load(npz, cloud)
            n = point_count(cloud)
        except Exception as e:  # noqa: BLE001
            st.notices.append(f"{name}: its point edits couldn't be read ({e}).")
            continue
        if pe.n != n or (d.get("points") is not None and int(d["points"]) != n):
            st.notices.append(f"{name}: the point cloud has changed since it was edited ({n:,} points, the edits "
                              f"are for {pe.n:,}), so its point edits weren't applied.")
            continue
        st.point_edits[os.path.abspath(cloud)] = pe


def save_project(path: str, project: Project) -> None:
    """Write atomically (temp file + rename), so a crash mid-save never corrupts the project."""
    proj_dir = os.path.dirname(os.path.abspath(path))
    edits = _save_edits(path, project)
    doc = {
        "format": FORMAT,
        "version": VERSION,
        "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "volcalc_version": _version(),
        "sites": [{"name": st.name, "cache_key": st.cache_key, "surface": _surface_doc(st, proj_dir),
                   "volumes": _volumes_doc(st.volumes), "view": st.view, "notes": st.notes,
                   **({"accuracy": st.accuracy} if st.accuracy else {}),
                   **({"exclusions": [a.to_dict() for a in st.exclusions]} if st.exclusions else {}),
                   **({"sections": [x.to_dict() for x in st.sections]} if st.sections else {}),
                   **({"ortho": dict(_file_doc(st.ortho_path or st.ortho_stored_path, proj_dir),
                                     **({"options": dict(st.ortho_options)} if st.ortho_options else {}))}
                      if (st.ortho_path or st.ortho_stored_path) else {}),
                   **({"surface_models": [dict(_file_doc(m.path or m.stored_path, proj_dir), **m.to_dict())
                                          for m in st.surface_models if (m.path or m.stored_path)]}
                      if st.surface_models else {}),
                   **({"surface_name": st.surface_name} if st.surface_name else {}),
                   **({"changes": [c.to_dict() for c in st.changes]} if st.changes else {}),
                   **({"point_edits": e} if e else {})}
                  for st, e in zip(project.sites, edits)],
        "active_site": int(project.active_site) if 0 <= project.active_site < len(project.sites) else 0,
        "view": project.view,
        "notes": project.notes,
    }
    fd, tmp = tempfile.mkstemp(prefix=".vcproj-", suffix=".tmp", dir=proj_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=1, default=float)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load_project(path: str) -> Project:
    with open(path, encoding="utf-8") as f:
        doc = json.load(f)
    if doc.get("format") != FORMAT:
        raise ValueError(f"{os.path.basename(path)} is not a VolCalc project file.")
    if int(doc.get("version", 1)) > VERSION:
        raise ValueError("This project was saved by a newer version of VolCalc.")
    proj_dir = os.path.dirname(os.path.abspath(path))
    view = dict(doc.get("view") or {})
    if "sites" in doc:
        site_docs = doc.get("sites") or []
    else:  # version 1: one surface, its volumes; the map extent and selection were in the project view
        surf = doc.get("surface") or {}
        stem = os.path.splitext(os.path.basename(surf.get("path") or ""))[0]
        site_view = {k: view.pop(k) for k in ("map_xlim", "map_ylim", "selected") if k in view}
        site_docs = [{"name": stem or "Site 1", "cache_key": "", "surface": doc.get("surface"),
                      "volumes": doc.get("volumes") or [], "view": site_view}]
    sites, used = [], set()
    for k, sd in enumerate(site_docs):
        st = _load_site(sd, proj_dir, k)
        base, n = st.name, 2
        while st.name.casefold() in used:  # names must be unique (hand-edited files)
            st.name = f"{base} ({n})"
            n += 1
        used.add(st.name.casefold())
        sites.append(st)
    if not sites:
        sites = [Site()]
    keys = [s.cache_key for s in sites]
    if len(set(keys)) != len(keys):  # duplicated cache keys would share a cache file
        for k, st in enumerate(sites):
            st.cache_key = "" if k == 0 else f"site{k + 1}"
    active = doc.get("active_site", 0)
    return Project(sites=sites, view=view, notes=doc.get("notes", ""), saved_with=doc.get("volcalc_version"),
                   active_site=active if isinstance(active, int) and 0 <= active < len(sites) else 0)


def dataset_name(path: Optional[str]) -> str:
    return os.path.splitext(os.path.basename(path or ""))[0] or "Surface"


def _make_star(st: Site, name: str) -> None:
    """Swap the ★ dataset (the site surface) with the dataset `name`. References to them (changes, volume bases)
    follow: "" always means the ★ dataset."""
    from .models import SurfaceModel, guess_kind, unique_name

    k = next((i for i, m in enumerate(st.surface_models) if m.name == name), None)
    if k is None:
        return
    m = st.surface_models[k]
    old_name = st.surface_name or dataset_name(st.surface_path or st.surface_stored_path)
    old_name = unique_name(old_name, [x.name for x in st.surface_models if x is not m])
    old = SurfaceModel(old_name, st.surface_path or "", guess_kind(st.surface_path or st.surface_stored_path or ""),
                       kwargs=dict(st.surface_kwargs or {}), stored_path=st.surface_stored_path)
    st.surface_models[k] = old
    st.surface_path, st.surface_stored_path = (m.path or None), m.stored_path
    st.surface_kwargs = dict(m.kwargs or {})
    st.surface_name = m.name
    st.volume_surface = ""

    def swap(n):
        return old_name if n == "" else ("" if n == name else n)

    for c in st.changes:
        c.a, c.b = swap(c.a), swap(c.b)
    for v in st.volumes:
        s = getattr(v, "settings", None)
        if s is not None and getattr(s, "base_surface", ""):
            s.base_surface = swap(s.base_surface)


def _load_site(sd: dict, proj_dir: str, index: int) -> Site:
    st = Site(name=str(sd.get("name") or f"Site {index + 1}").strip() or f"Site {index + 1}",
              view=dict(sd.get("view") or {}), notes=sd.get("notes", ""), accuracy=dict(sd.get("accuracy") or {}),
              cache_key=_safe_key(sd.get("cache_key", "" if index == 0 else f"site{index + 1}")))
    surf = sd.get("surface")
    if surf:
        st.surface_stored_path = surf.get("path")
        st.surface_kwargs = surf.get("load_options") or {}
        st.crs_wkt = surf.get("crs_wkt")
        candidates = []
        if surf.get("relative_path"):
            candidates.append(os.path.normpath(os.path.join(proj_dir, surf["relative_path"])))
        if surf.get("path"):
            candidates.append(surf["path"])
            # same file name next to the project (e.g. folder copied to another machine)
            candidates.append(os.path.join(proj_dir, os.path.basename(surf["path"])))
        st.surface_path = next((c for c in candidates if os.path.exists(c)), None)
    if isinstance(sd.get("ortho"), dict):
        st.ortho_stored_path = sd["ortho"].get("path")
        st.ortho_path = _find_file(sd["ortho"], proj_dir)
        st.ortho_options = dict(sd["ortho"].get("options") or {})
    from .models import Change, SurfaceModel

    for d in sd.get("surface_models") or []:
        if not isinstance(d, dict) or not d.get("name"):
            continue
        found = _find_file(d, proj_dir)
        st.surface_models.append(SurfaceModel(name=str(d["name"]), path=found or "", kind=str(d.get("kind", "DEM")),
                                              kwargs=dict(d.get("kwargs") or {}), visible=bool(d.get("visible", True)),
                                              stored_path=d.get("path"),
                                              surface_visible=bool(d.get("surface_visible", True))))
    st.surface_name = str(sd.get("surface_name") or "")
    _load_edits(st, sd.get("point_edits"), proj_dir)
    names = {m.name for m in st.surface_models}
    vs = sd.get("volume_surface") or ""
    for d in sd.get("changes") or []:
        try:
            c = Change.from_dict(d)
        except (TypeError, ValueError, AttributeError):
            continue
        if all(x == "" or x in names for x in (c.a, c.b)) and c.a != c.b:
            st.changes.append(c)
    from .exclusions import ExclusionArea

    for d in sd.get("exclusions") or []:
        try:
            st.exclusions.append(ExclusionArea.from_dict(d))
        except (KeyError, TypeError, ValueError):
            pass  # a damaged entry in a hand-edited file
    from .sections import Section

    for d in sd.get("sections") or []:
        try:
            sec = Section.from_dict(d)
            if len(sec.coords) >= 2:
                st.sections.append(sec)
        except (KeyError, TypeError, ValueError):
            pass
    for i, v in enumerate(sd.get("volumes") or []):
        st.volumes.append(ProjectVolume(
            name=str(v.get("name") or f"Volume {i + 1}"),
            polygon=polygon_from_coords(v["polygon"]),
            settings=settings_from_dict(v.get("settings")),
            display=v.get("display") or {},
            visible=bool(v.get("visible", True)),
            last_result=v.get("last_result"),
        ))
    if vs in names:  # a project from before ★: volumes were computed from a model, which now becomes the ★ dataset
        _make_star(st, vs)  # (the volumes' results were measured on it: they stay valid)
    return st


def _safe_key(key) -> str:
    """Cache keys become part of a file name: letters, digits, - and _ only."""
    return "".join(c for c in str(key or "") if c.isalnum() or c in "-_")[:40]


def new_cache_key(existing) -> str:
    existing = set(existing)
    n = 2
    while f"site{n}" in existing:
        n += 1
    return f"site{n}"


def _version() -> str:
    from . import __version__

    return __version__


def changed_since_save(vol: ProjectVolume, r, rel_tol: float = 1e-4) -> Optional[str]:
    """Message if a recomputed result differs from the one stored in the project."""
    old = vol.last_result
    if not old or r is None:
        return None
    a, b = float(old.get("net", 0.0)), float(r.net)
    if abs(a - b) > max(rel_tol * max(abs(a), abs(b)), 1e-3):  # near-zero volumes: ignore numerical noise
        return f"{vol.name}: net was {a:,.1f}, now {b:,.1f} {r.units['volume_label']}"
    return None
