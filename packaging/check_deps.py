"""Checks that the build environment has every library the standalone build needs.

Used by build_windows.bat (to install missing libraries even on a fast build that reuses its environment)
and by volcalc.spec (so a build never silently leaves a library out of the exe).

    python packaging/check_deps.py      exit code 1 and a list if anything is missing
"""
import importlib.util
import sys

# import names (pip names differ for some: lazrs -> lazrs, PySide6 -> PySide6, ...)
REQUIRED = ["numpy", "scipy", "shapely", "matplotlib", "rasterio", "pyproj", "laspy", "lazrs", "PySide6",
            "pyqtgraph", "pyvista", "pyvistaqt", "pyogrio", "reportlab", "ezdxf", "PyInstaller"]


def missing() -> list:
    out = []
    for name in REQUIRED:
        try:
            if importlib.util.find_spec(name) is None:
                out.append(name)
        except (ImportError, ValueError):
            out.append(name)
    return out


if __name__ == "__main__":
    m = missing()
    if m:
        print("Missing from the build environment: " + ", ".join(m))
        sys.exit(1)
