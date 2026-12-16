"""Checks that the build environment has every library the standalone build needs.

Used by build_windows.bat (to install missing libraries even on a fast build that reuses its environment)
and by volcalc.spec (so a build never silently leaves a library out of the exe).

    python packaging/check_deps.py          exit code 1 and a list if anything is missing
    python packaging/check_deps.py --gui    the same for running the app from source (no PyInstaller)
"""
import importlib.util
import sys

# import names (pip names differ for some: lazrs -> lazrs, PySide6 -> PySide6, ...)
REQUIRED = ["numpy", "scipy", "shapely", "matplotlib", "rasterio", "pyproj", "laspy", "lazrs", "PySide6",
            "pyqtgraph", "pyvista", "pyvistaqt", "pyogrio", "reportlab", "ezdxf", "PyInstaller"]


def missing(gui_only: bool = False) -> list:
    out = []
    for name in REQUIRED:
        if gui_only and name == "PyInstaller":
            continue
        try:
            if importlib.util.find_spec(name) is None:
                out.append(name)
        except (ImportError, ValueError):
            out.append(name)
    return out


if __name__ == "__main__":
    m = missing(gui_only="--gui" in sys.argv)
    if m:
        print("Missing from the build environment: " + ", ".join(m))
        sys.exit(1)
