"""VolCalc project files (.vcproj): surface reference + load options, volumes, settings, view.

A project is plain, human-readable JSON. It references the surface file instead of embedding
it. The path is stored both relative to the project file (so a project folder can be moved or
shared) and absolute (fallback). Volumes are recomputed on open; the last computed numbers are
stored too, as a record of what was reported and to detect that the surface data has changed.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Optional

from shapely.geometry import Polygon

from .base import BaseMethod
from .volume import VolumeSettings

PROJECT_EXT = ".vcproj"
FORMAT = "volcalc-project"
VERSION = 1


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
class Project:
    surface_path: Optional[str] = None  # resolved absolute path (None if not found on load)
    surface_stored_path: Optional[str] = None  # absolute path as written in the file
    surface_kwargs: dict = field(default_factory=dict)
    crs_wkt: Optional[str] = None
    volumes: list = field(default_factory=list)
    view: dict = field(default_factory=dict)
    notes: str = ""
    saved_with: Optional[str] = None  # VolCalc version that wrote the file


def save_project(path: str, project: Project) -> None:
    """Write atomically (temp file + rename), so a crash mid-save never corrupts the project."""
    proj_dir = os.path.dirname(os.path.abspath(path))
    surf = None
    if project.surface_path:
        abs_p = os.path.abspath(project.surface_path)
        try:
            rel = os.path.relpath(abs_p, proj_dir)
        except ValueError:  # different drive on Windows
            rel = None
        surf = {"path": abs_p, "relative_path": rel, "load_options": project.surface_kwargs,
                "crs_wkt": project.crs_wkt}
    doc = {
        "format": FORMAT,
        "version": VERSION,
        "saved": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "volcalc_version": _version(),
        "surface": surf,
        "volumes": [{"name": v.name, "visible": v.visible, "polygon": polygon_to_coords(v.polygon),
                     "settings": settings_to_dict(v.settings), "display": v.display,
                     "last_result": v.last_result} for v in project.volumes],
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
    p = Project(view=doc.get("view") or {}, notes=doc.get("notes", ""), saved_with=doc.get("volcalc_version"))
    surf = doc.get("surface")
    if surf:
        p.surface_stored_path = surf.get("path")
        p.surface_kwargs = surf.get("load_options") or {}
        p.crs_wkt = surf.get("crs_wkt")
        proj_dir = os.path.dirname(os.path.abspath(path))
        candidates = []
        if surf.get("relative_path"):
            candidates.append(os.path.normpath(os.path.join(proj_dir, surf["relative_path"])))
        if surf.get("path"):
            candidates.append(surf["path"])
            # same file name next to the project (e.g. folder copied to another machine)
            candidates.append(os.path.join(proj_dir, os.path.basename(surf["path"])))
        p.surface_path = next((c for c in candidates if os.path.exists(c)), None)
    for i, v in enumerate(doc.get("volumes") or []):
        p.volumes.append(ProjectVolume(
            name=str(v.get("name") or f"Volume {i + 1}"),
            polygon=polygon_from_coords(v["polygon"]),
            settings=settings_from_dict(v.get("settings")),
            display=v.get("display") or {},
            visible=bool(v.get("visible", True)),
            last_result=v.get("last_result"),
        ))
    return p


def _version() -> str:
    from . import __version__

    return __version__


def changed_since_save(vol: ProjectVolume, r, rel_tol: float = 1e-4) -> Optional[str]:
    """Message if a recomputed result differs from the one stored in the project."""
    old = vol.last_result
    if not old or r is None:
        return None
    a, b = float(old.get("net", 0.0)), float(r.net)
    if abs(a - b) > rel_tol * max(abs(a), abs(b), 1e-9):
        return f"{vol.name}: net was {a:,.1f}, now {b:,.1f} {r.units['volume_label']}"
    return None
