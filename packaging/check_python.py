"""Can this Python run VolCalc? Used by run_volcalc.bat to pick a Python and to check its environment.

VolCalc's libraries (LAZ support, the 3D view, Qt, GDAL) come as ready-made packages only for the standard 64-bit
Python 3.11-3.14 on Windows. With any other Python (32-bit, ARM64, free-threaded "3.13t", too old or too new) pip
would try to compile them and fail. Prints a one-line description; exit code 0 if suitable, 1 if not.
"""
import platform
import sys
import sysconfig

plat = sysconfig.get_platform()
ver = sys.version_info[:2]
free_threaded = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))
desc = f"Python {platform.python_version()}, {plat}{', free-threaded' if free_threaded else ''}: {sys.executable}"

problems = []
if not (3, 11) <= ver <= (3, 14):
    problems.append("needs Python 3.11 to 3.14")
if free_threaded:
    problems.append("free-threaded builds are not supported")
if sys.platform == "win32" and plat != "win-amd64":
    problems.append("needs the 64-bit (x64) Windows installer" + (" (this one is ARM64)" if "arm" in plat else
                                                                  " (this one is 32-bit)" if plat == "win32" else ""))
print(desc + ("  -> OK" if not problems else "  -> not usable: " + "; ".join(problems)))
sys.exit(1 if problems else 0)
