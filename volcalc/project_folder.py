"""Project folders: one folder holding a project file and every file it uses.

    <Name>/
        <Name>.vcproj          the project (paths stored relative to it, so the folder can be moved or shared)
        <Name>.vccache         processed surface(s), when saved with the project
        data/                  surfaces (LAS/LAZ/DEM, with their sidecar files), orthophotos, the report logo
        exports/               default place for CSV, GeoJSON, DXF, contours… exports
        reports/               default place for PDF reports

Files are copied, never moved: the originals stay where they are.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from typing import Callable, Optional

SUBFOLDERS = ("data", "exports", "reports")
# files that belong with a data file and are copied with it (same stem, or the full name + suffix)
SIDECAR_SUFFIXES = {
    ".las": [".lax", ".prj", ".las.prj"],
    ".laz": [".lax", ".prj", ".laz.prj"],
    ".tif": [".tfw", ".tifw", ".tif.aux.xml", ".aux.xml", ".tif.ovr", ".ovr", ".prj", ".tif.msk", ".msk"],
    ".tiff": [".tfw", ".tiffw", ".tiff.aux.xml", ".aux.xml", ".tiff.ovr", ".ovr", ".prj", ".tiff.msk", ".msk"],
    ".img": [".img.aux.xml", ".aux.xml", ".rrd", ".ige", ".prj"],
    ".asc": [".prj", ".asc.aux.xml"],
    ".png": [], ".jpg": [], ".jpeg": [],
}
ProgressFn = Optional[Callable[[str, float], bool]]  # (message, fraction) -> False to cancel


@dataclass
class DataFile:
    """A file the project uses."""
    kind: str  # "surface" | "ortho" | "model" | "logo"
    path: str  # the file itself
    site: str = ""
    sidecars: list = field(default_factory=list)

    @property
    def files(self) -> list:
        return [self.path] + self.sidecars

    @property
    def size(self) -> int:
        return sum(os.path.getsize(f) for f in self.files if os.path.isfile(f))

    @property
    def label(self) -> str:
        return {"surface": "Surface", "ortho": "Orthophoto", "model": "Surface model", "logo": "Report logo"}.get(
            self.kind, self.kind)


def sidecars(path: str) -> list:
    """Existing companion files of a data file (world files, .aux.xml, .ovr, LAS indexes, .prj …)."""
    stem, ext = os.path.splitext(path)
    out = []
    for suf in SIDECAR_SUFFIXES.get(ext.lower(), []):
        for cand in (path + suf[len(ext):] if suf.lower().startswith(ext.lower() + ".") else stem + suf,):
            if os.path.isfile(cand) and cand not in out and os.path.normcase(cand) != os.path.normcase(path):
                out.append(cand)
    return out


def project_files(sites, report_meta: Optional[dict] = None) -> list:
    """Every existing data file the project's sites and report settings use (each file once).
    sites: objects with name, surface path (surface_path, or ref_path) and accuracy dict."""
    out, seen = [], set()

    def add(kind, path, site=""):
        if not path or not os.path.isfile(path):
            return
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            return
        seen.add(key)
        out.append(DataFile(kind, os.path.abspath(path), site, sidecars(os.path.abspath(path))))

    for st in sites:
        add("surface", getattr(st, "surface_path", None) or getattr(st, "ref_path", None), st.name)
        add("ortho", getattr(st, "ortho_path", None), st.name)
        for m in getattr(st, "surface_models", None) or []:
            add("model", m.path, st.name)
        add("ortho", (getattr(st, "accuracy", None) or {}).get("ortho"), st.name)
    add("logo", (report_meta or {}).get("logo_path"))
    return out


def inside(path: str, folder: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(folder)]) == os.path.abspath(folder)
    except ValueError:  # different drives
        return False


def outside_files(files, folder: str) -> list:
    return [f for f in files if not inside(f.path, folder)]


def make_folder(parent: str, name: str) -> str:
    """Create <parent>/<name>/ with its subfolders; returns the folder. An existing folder is reused."""
    folder = os.path.join(parent, safe_name(name))
    os.makedirs(folder, exist_ok=True)
    for sub in SUBFOLDERS:
        os.makedirs(os.path.join(folder, sub), exist_ok=True)
    return folder


def safe_name(name: str) -> str:
    bad = '<>:"/\\|?*'
    s = "".join("_" if c in bad or ord(c) < 32 else c for c in name).strip().rstrip(".")
    return s or "Project"


def is_project_folder(project_path: Optional[str]) -> bool:
    """True when the project sits in a folder laid out by make_folder."""
    if not project_path:
        return False
    d = os.path.dirname(os.path.abspath(project_path))
    return os.path.isdir(os.path.join(d, "data"))


def _same_file(a: str, b: str) -> bool:
    try:
        return os.path.getsize(a) == os.path.getsize(b) and int(os.path.getmtime(a)) == int(os.path.getmtime(b))
    except OSError:
        return False


def _target(data_dir: str, src: str, taken: set) -> str:
    """Where src goes in data/: its own name, or name (2).ext when a different file already has that name."""
    base = os.path.basename(src)
    stem, ext = os.path.splitext(base)
    n = 1
    while True:
        cand = os.path.join(data_dir, base if n == 1 else f"{stem} ({n}){ext}")
        key = os.path.normcase(cand)
        if key not in taken and (not os.path.exists(cand) or _same_file(src, cand)):
            taken.add(key)
            return cand
        n += 1


def copy_files(files, folder: str, progress: ProgressFn = None, chunk: int = 8 << 20) -> dict:
    """Copy data files (with their sidecars) into <folder>/data. Returns {old path: new path} for the main files.
    Files already in the folder are left alone; a copy that is already there (same size and time) is not
    copied again. Raises InterruptedError if progress() returns False."""
    data_dir = os.path.join(folder, "data")
    os.makedirs(data_dir, exist_ok=True)
    todo = [f for f in files if not inside(f.path, folder)]
    total = max(sum(f.size for f in todo), 1)
    done = 0
    mapping, taken = {}, set()
    for f in todo:
        main_new = _target(data_dir, f.path, taken)
        new_stem = os.path.splitext(main_new)[0]
        old_stem = os.path.splitext(f.path)[0]
        pairs = [(f.path, main_new)]
        for sc in f.sidecars:  # keep the companion's name in step with the main file's (possibly renamed) name
            if sc.startswith(f.path):
                pairs.append((sc, main_new + sc[len(f.path):]))
            else:
                pairs.append((sc, new_stem + sc[len(old_stem):]))
        for src, dst in pairs:
            size = os.path.getsize(src)
            if os.path.exists(dst) and _same_file(src, dst):
                done += size
                continue
            tmp = dst + ".part"
            with open(src, "rb") as fi, open(tmp, "wb") as fo:
                while True:
                    buf = fi.read(chunk)
                    if not buf:
                        break
                    fo.write(buf)
                    done += len(buf)
                    if progress and progress(f"Copying {os.path.basename(src)}", done / total) is False:
                        fo.close()
                        os.remove(tmp)
                        raise InterruptedError("Copy cancelled")
            shutil.copystat(src, tmp)
            os.replace(tmp, dst)
        mapping[f.path] = main_new
    if progress:
        progress("Copied", 1.0)
    return mapping


def free_space(folder: str) -> int:
    p = folder
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    try:
        return shutil.disk_usage(p or ".").free
    except OSError:
        return -1


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:,.0f} {unit}" if unit == "B" else f"{n:,.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"
