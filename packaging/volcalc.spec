# PyInstaller spec: builds dist/VolCalc/ containing
#   VolCalc.exe      - desktop app (no console window)
#   volcalc-cli.exe  - command line (compute / selftest)
# Build:  pyinstaller --noconfirm --clean packaging/volcalc.spec
import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
sys.path.insert(0, ROOT)
ICON = os.path.join(SPECPATH, "volcalc.ico")
WIN = sys.platform == "win32"

# --- engine dependencies (shared by both executables)
hidden = [
    "lazrs",  # LAZ decompression, imported lazily by laspy
    "laspy.compression",
    "rasterio.sample", "rasterio.vrt", "rasterio._features", "rasterio.features",
    "scipy.interpolate", "scipy.ndimage", "scipy.spatial",
    "matplotlib.tri",
    "pyogrio._geometry", "pyogrio._io",
]
hidden += collect_submodules("rasterio")
hidden += collect_submodules("laspy")
hidden += collect_submodules("ezdxf") + collect_submodules("reportlab")
datas = [(os.path.join(ROOT, "volcalc", "gui", "volcalc.png"), "volcalc/gui")]
datas += collect_data_files("pyproj")      # PROJ database
datas += collect_data_files("rasterio")    # GDAL / PROJ data shipped with the wheel
datas += collect_data_files("pyogrio")
datas += collect_data_files("reportlab") + collect_data_files("ezdxf")
binaries = collect_dynamic_libs("lazrs") + collect_dynamic_libs("pyogrio")

# Optional extras that pyvista/matplotlib/etc. pull in if they happen to be installed.
# NOTE: do not exclude 'pooch' - pyvista imports it at startup.
common_excludes = ["tkinter", "IPython", "jupyter", "notebook", "pytest", "PyQt5", "PyQt6", "PySide2", "gi",
                   "trame", "trame_vtk", "trame_vuetify", "panel", "bokeh", "cv2", "imageio_ffmpeg",
                   "pandas", "geopandas", "sphinx", "docutils",
                   "mypy", "mypyc", "librt"]  # pyvista only loads its mypy plugin if mypy is importable

# --- GUI: add Qt, VTK/pyvista
# Only the VTK modules pyvista actually uses (collecting all of vtkmodules adds ~500 MB)
vtk_hidden = [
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
] + collect_submodules("pyvista", filter=lambda n: not any(x in n for x in (".trame", ".jupyter", "examples")))
gui_hidden = hidden + vtk_hidden + [
    "matplotlib.backends.backend_qtagg",
    "pyvistaqt",
    "vtkmodules.qt.QVTKRenderWindowInteractor",
]
gui_datas = datas + collect_data_files("pyvista")

a_gui = Analysis(
    [os.path.join(SPECPATH, "launch_gui.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=gui_datas,
    hiddenimports=gui_hidden,
    excludes=common_excludes + ["PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.Qt3DCore",
                                "PySide6.QtQuick", "PySide6.QtQml", "PySide6.QtMultimedia"],
    noarchive=False,
)
a_cli = Analysis(
    [os.path.join(SPECPATH, "launch_cli.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=gui_datas,
    hiddenimports=hidden + vtk_hidden,  # pyvista/VTK so command-line PDF reports can include 3D views
    excludes=common_excludes + ["PySide6", "pyvistaqt", "qtpy"],
    noarchive=False,
)

pyz_gui = PYZ(a_gui.pure)
pyz_cli = PYZ(a_cli.pure)

exe_gui = EXE(
    pyz_gui, a_gui.scripts, [],
    exclude_binaries=True,
    name="VolCalc",
    console=False,
    icon=ICON if WIN else None,
    upx=False,
)
exe_cli = EXE(
    pyz_cli, a_cli.scripts, [],
    exclude_binaries=True,
    name="volcalc-cli",
    console=True,
    icon=ICON if WIN else None,
    upx=False,
)

coll = COLLECT(
    exe_gui, a_gui.binaries, a_gui.datas,
    exe_cli, a_cli.binaries, a_cli.datas,
    upx=False,
    name="VolCalc",
)
