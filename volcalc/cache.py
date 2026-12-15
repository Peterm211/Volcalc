"""Processed-surface cache saved next to a project (<project>.vccache).

Opening a project normally re-reads the point cloud, grids it and fills the gaps, which can take
minutes on big clouds. The cache stores the finished grid (and the 3D display points), so a project
reopens in seconds. It is only used while it still matches the surface file (name, size, modification
time) and the load options. If the surface file is gone, the cache alone is enough to open the
project, so a project folder can be shared without the original point cloud.

Format: an uncompressed NumPy .npz (fast to read, no pickling). Elevations are stored as float32
offsets from the minimum elevation; this keeps them to about 1e-5 units (far below any survey precision)
while halving the size.
"""
from __future__ import annotations

import json
import os
import tempfile
from typing import Optional

import numpy as np
from affine import Affine

from .surface import Surface

CACHE_EXT = ".vccache"
CACHE_VERSION = 1


def cache_path_for(project_path: str, site_key: str = "") -> str:
    """<project>.vccache for the first site (and single-site projects); <project>.<key>.vccache for others."""
    stem = os.path.splitext(project_path)[0]
    return f"{stem}.{site_key}{CACHE_EXT}" if site_key else stem + CACHE_EXT


def _norm_kwargs(kwargs: dict) -> str:
    return json.dumps(kwargs or {}, sort_keys=True, default=str)


def fingerprint(surface_path: str, kwargs: dict) -> Optional[dict]:
    """Identity of a surface file + load options; None if the file does not exist."""
    try:
        st = os.stat(surface_path)
    except OSError:
        return None
    return {"name": os.path.basename(surface_path), "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns),
            "kwargs": _norm_kwargs(kwargs), "cache_version": CACHE_VERSION}


def fingerprints_match(a: Optional[dict], b: Optional[dict]) -> bool:
    return bool(a and b) and all(a.get(k) == b.get(k) for k in ("name", "size", "mtime_ns", "kwargs",
                                                                  "cache_version"))


def save_surface_cache(path: str, surface: Surface, fp: Optional[dict]) -> int:
    """Write atomically; returns the file size in bytes."""
    z = surface.z
    finite = np.isfinite(z)
    zoff = float(np.nanmin(z)) if finite.any() else 0.0
    arrays = {
        "z": np.where(finite, z - zoff, np.nan).astype(np.float32),
        "zoff": np.array(zoff),
        "transform": np.array(tuple(surface.transform)[:6], dtype=float),
        "meta": np.array(json.dumps({
            "fingerprint": fp, "kind": surface.kind, "source": surface.source, "info": surface.info,
            "crs_wkt": surface.crs.to_wkt() if surface.crs is not None else None,
            "cache_version": CACHE_VERSION,
        }, default=float)),
    }
    if surface.display_xyz is not None and len(surface.display_xyz):
        origin = surface.display_xyz.mean(axis=0)
        arrays["disp_origin"] = origin
        arrays["disp_xyz"] = (surface.display_xyz - origin).astype(np.float32)
        arrays["disp_rgb"] = np.asarray(surface.display_rgb, dtype=np.uint8)
        if surface.display_intensity is not None:
            arrays["disp_int"] = np.asarray(surface.display_intensity, dtype=np.float32)
        if surface.display_class is not None:
            arrays["disp_cls"] = np.asarray(surface.display_class, dtype=np.uint8)
    if surface.intensity is not None:
        arrays["intensity"] = np.asarray(surface.intensity, dtype=np.float32)
    if getattr(surface, "rgb", None) is not None:
        arrays["rgb"] = np.asarray(surface.rgb, dtype=np.uint8)
    if surface.filled_mask is not None:
        arrays["filled_mask"] = np.packbits(np.asarray(surface.filled_mask, bool), axis=None)
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".vccache-", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            np.savez(f, **arrays)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return os.path.getsize(path)


def read_cache_meta(path: str) -> Optional[dict]:
    """Just the metadata (cheap: does not read the grid). None if missing or unreadable."""
    try:
        with np.load(path, allow_pickle=False) as npz:
            meta = json.loads(str(npz["meta"]))
        return meta if meta.get("cache_version") == CACHE_VERSION else None
    except Exception:  # noqa: BLE001 - missing, truncated or foreign file
        return None


def load_surface_cache(path: str) -> Surface:
    from pyproj import CRS

    with np.load(path, allow_pickle=False) as npz:
        meta = json.loads(str(npz["meta"]))
        z = npz["z"].astype(np.float64) + float(npz["zoff"])
        a, b, c, d, e, f = (float(v) for v in npz["transform"])
        disp_xyz = disp_rgb = None
        if "disp_xyz" in npz:
            disp_xyz = npz["disp_xyz"].astype(np.float64) + npz["disp_origin"]
            disp_rgb = npz["disp_rgb"]
        disp_int = npz["disp_int"] if "disp_int" in npz else None  # caches from 0.6+
        disp_cls = npz["disp_cls"] if "disp_cls" in npz else None
        intensity = npz["intensity"].astype(np.float32) if "intensity" in npz else None  # caches from 0.5+
        rgb = npz["rgb"] if "rgb" in npz else None  # caches from 0.7+
        filled_mask = None
        if "filled_mask" in npz:
            filled_mask = np.unpackbits(npz["filled_mask"], count=z.size).reshape(z.shape).astype(bool)
    crs = CRS.from_wkt(meta["crs_wkt"]) if meta.get("crs_wkt") else None
    surf = Surface(z, Affine(a, b, c, d, e, f), crs, source=meta.get("source", ""), kind=meta.get("kind", "dem"),
                   display_xyz=disp_xyz, display_rgb=disp_rgb, info=meta.get("info") or {},
                   intensity=intensity, filled_mask=filled_mask, display_intensity=disp_int,
                   display_class=disp_cls, rgb=rgb)
    surf.info["from_cache"] = os.path.basename(path)
    return surf


def usable_cache(project_path: str, surface_path: Optional[str], kwargs: dict,
                 site_key: str = "") -> tuple[Optional[str], str]:
    """(cache path or None, reason). A cache is usable if it matches the surface file and options, or if
    the surface file is missing (then the cache is all there is)."""
    cp = cache_path_for(project_path, site_key)
    meta = read_cache_meta(cp) if os.path.exists(cp) else None
    if meta is None:
        return None, "no cache"
    stored = meta.get("fingerprint") or {}
    if stored.get("kwargs") != _norm_kwargs(kwargs):
        return None, "load options changed"
    if surface_path and os.path.exists(surface_path):
        if fingerprints_match(stored, fingerprint(surface_path, kwargs)):
            return cp, "matches surface file"
        return None, "surface file changed"
    return cp, "surface file not found; using cache"
