# PyInstaller spec: builds dist/VolCalc/ containing
#   VolCalc.exe      - desktop app (no console window)
#   volcalc-cli.exe  - command line (compute / report / contours / selftest)
# Build:  packaging\build_windows.bat   (or: pyinstaller --noconfirm packaging/volcalc.spec)
#
# Speed:
#  - Both programs come from ONE analysis of the dependencies (the slow part).
#  - VolCalc's own code is not analysed: after the build it is copied into the app folder as source and
#    compiled (see the end of this file). The libraries it imports are found by reading its import statements.
#    So when only VolCalc's code changes, PyInstaller's cached analysis stays valid and a rebuild takes seconds.
#    A new import changes the import list, which re-runs the analysis automatically.
#  - The lists of lazily imported submodules (rasterio, laspy, ezdxf, reportlab, pyvista) are worked out once
#    and kept in the work folder until one of those libraries changes version.
#  Keep the work folder between builds (don't pass --clean) so all of this can be reused.
import importlib.metadata
import json
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
sys.path.insert(0, ROOT)
ICON = os.path.join(SPECPATH, "volcalc.ico")
WIN = sys.platform == "win32"
WORK = globals().get("workpath") or os.path.join(ROOT, "build", "volcalc")


def _version(dist):
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return "-"


def _collected_submodules():
    """collect_submodules() imports each package in a subprocess and walks it, which takes a while: cache the
    result, keyed by the library versions."""
    key = {d: _version(d) for d in ("rasterio", "laspy", "ezdxf", "reportlab", "pyvista", "pyqtgraph",
                                    "pyinstaller")}
    key["python"] = sys.version
    cache = os.path.join(WORK, "collected_submodules.json")
    try:
        with open(cache) as f:
            doc = json.load(f)
        if doc.get("key") == key:
            return doc["modules"]
    except (OSError, ValueError):
        pass
    mods = []
    for pkg in ("rasterio", "laspy", "ezdxf", "reportlab"):
        mods += collect_submodules(pkg)
    mods += collect_submodules("pyvista", filter=lambda n: not any(x in n for x in (".trame", ".jupyter",
                                                                                  "examples")))
    # 2D map. Only the plain-Qt parts: the 3D (pyqtgraph.opengl), Jupyter and example modules are left out.
    mods += collect_submodules("pyqtgraph", filter=lambda n: not any(x in n for x in (
        ".examples", ".opengl", ".jupyter", ".canvas", ".flowchart", ".console", ".multiprocess", "dockarea")))
    os.makedirs(WORK, exist_ok=True)
    with open(cache, "w") as f:
        json.dump({"key": key, "modules": mods}, f)
    return mods


PKG = os.path.join(ROOT, "volcalc")

# Stop here rather than build an exe that fails on start with "No module named ...".
sys.path.insert(0, SPECPATH)
from check_deps import missing  # noqa: E402

_missing = missing()
if _missing:
    raise SystemExit("\nBuild stopped - missing from this Python environment: " + ", ".join(_missing) +
                     "\nRun  packaging\\build_windows.bat update  (or pip install them) and build again.\n")


def _package_files():
    """VolCalc's source files (and its icon) as (file, folder in the app) pairs."""
    out = []
    for d, dirs, files in os.walk(PKG):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        rel = os.path.relpath(d, ROOT)
        out += [(os.path.join(d, f), rel) for f in sorted(files) if f.endswith((".py", ".png"))]
    return sorted(out)


def _package_imports():
    """Every module VolCalc's code imports (outside VolCalc itself), so the analysis collects them although
    the package itself is not analysed."""
    import ast
    import importlib.util

    names = set()
    for path, _ in _package_files():
        if not path.endswith(".py"):
            continue
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read(), path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(n.name for n in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module)
                names.update(f"{node.module}.{n.name}" for n in node.names)  # "from pkg import submodule"
    out = []
    for n in sorted(names):
        if n.split(".")[0] == "volcalc":
            continue
        try:
            if importlib.util.find_spec(n) is not None:
                out.append(n)
        except (ImportError, ValueError, AttributeError):
            pass  # "from module import function": not a module
    return out


hidden = [
    "lazrs",  # LAZ decompression, imported lazily by laspy
    "laspy.compression",
    "rasterio.sample", "rasterio.vrt", "rasterio._features", "rasterio.features",
    "scipy.interpolate", "scipy.ndimage", "scipy.spatial",
    "matplotlib.tri",
    "pyogrio._geometry", "pyogrio._io",
    # 3D: only the VTK modules pyvista actually uses (collecting all of vtkmodules adds ~500 MB)
    "vtkmodules.vtkRenderingOpenGL2",
    "vtkmodules.vtkInteractionStyle",
    "vtkmodules.vtkRenderingFreeType",
    "vtkmodules.vtkRenderingAnnotation",
    "vtkmodules.vtkRenderingUI",
    "vtkmodules.vtkFiltersGeometry",
    "vtkmodules.vtkFiltersExtraction",
    "vtkmodules.vtkFiltersSources",
    "vtkmodules.vtkInteractionWidgets",
    "vtkmodules.util.numpy_support",
    "pooch",
    # GUI
    "matplotlib.backends.backend_qtagg",  # accuracy and report preview charts
    "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets",  # optional OpenGL 2D map (pyqtgraph imports these by name)
    "pyvistaqt",
    "vtkmodules.qt.QVTKRenderWindowInteractor",
] + _collected_submodules() + _package_imports()

datas = [
         # user guide and changelog, opened from the Home tab and the Help menu
         (os.path.join(ROOT, "docs", "VolCalc_Documentation.pdf"), "docs"),
         (os.path.join(ROOT, "CHANGELOG.md"), ".")]
datas += collect_data_files("pyproj")      # PROJ database
datas += collect_data_files("rasterio")    # GDAL / PROJ data shipped with the wheel
datas += collect_data_files("pyogrio")
datas += collect_data_files("reportlab") + collect_data_files("ezdxf")
datas += collect_data_files("pyvista")
binaries = collect_dynamic_libs("lazrs") + collect_dynamic_libs("pyogrio")

# Optional extras that pyvista/matplotlib/etc. pull in if they happen to be installed.
# NOTE: do not exclude 'pooch' - pyvista imports it at startup.
excludes = ["tkinter", "IPython", "jupyter", "notebook", "pytest", "PyQt5", "PyQt6", "PySide2", "gi",
            "trame", "trame_vtk", "trame_vuetify", "panel", "bokeh", "cv2", "imageio_ffmpeg",
            "pandas", "geopandas", "sphinx", "docutils",
            "mypy", "mypyc", "librt",  # pyvista only loads its mypy plugin if mypy is importable
            "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.Qt3DCore",
            "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtMultimedia",
            # PyInstaller adds "__main__" to this list itself; listing it here keeps the list the same from build
            # to build, otherwise every build looks changed and the cached analysis is never reused
            "__main__",
            "volcalc"]  # copied in as source instead (see the top)

# ONE analysis for both programs: the command line uses a subset of the desktop app's modules
a = Analysis(
    [os.path.join(SPECPATH, "launch_gui.py"), os.path.join(SPECPATH, "launch_cli.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden,
    excludes=excludes,
    noarchive=False,
)
pyz = PYZ(a.pure)


def scripts_for(entry):
    """PyInstaller's start-up scripts plus this program's own entry script (not the other program's)."""
    others = {"launch_gui", "launch_cli"} - {entry}
    return [s for s in a.scripts if s[0] not in others]


exe_gui = EXE(
    pyz, scripts_for("launch_gui"), [],
    exclude_binaries=True,
    name="VolCalc",
    console=False,
    icon=ICON if WIN else None,
    upx=False,
)
exe_cli = EXE(
    pyz, scripts_for("launch_cli"), [],
    exclude_binaries=True,
    name="volcalc-cli",
    console=True,
    icon=ICON if WIN else None,
    upx=False,
)

coll = COLLECT(
    exe_gui, exe_cli, a.binaries, a.datas,
    upx=False,
    name="VolCalc",
)


# ---------------------------------------------------------------------------------------------------------------
# VolCalc's own code: copied into <app>/_internal/volcalc (only files that changed) and compiled to bytecode with
# this Python, which is the one the app is frozen with. The frozen app imports it from there.
def _install_package():
    import filecmp
    import py_compile
    import shutil

    dest_root = os.path.join(DISTPATH, "VolCalc", "_internal")
    if not os.path.isdir(dest_root):
        raise SystemExit(f"Expected the app's library folder at {dest_root}")
    wanted = set()
    for src, rel in _package_files():
        dst = os.path.join(dest_root, rel, os.path.basename(src))
        wanted.add(os.path.normcase(dst))
        if not (os.path.exists(dst) and filecmp.cmp(src, dst, shallow=False)):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
        if dst.endswith(".py"):
            py_compile.compile(dst, doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
    pkg_dest = os.path.join(dest_root, "volcalc")
    for d, dirs, files in os.walk(pkg_dest):  # files deleted from the source
        if os.path.basename(d) == "__pycache__":
            continue
        for f in files:
            p = os.path.join(d, f)
            if os.path.normcase(p) not in wanted:
                os.remove(p)


_install_package()
