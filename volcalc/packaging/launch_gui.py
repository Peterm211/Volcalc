"""PyInstaller entry point for VolCalc.exe (windowed)."""
import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from volcalc.gui.app import run_app

    args = sys.argv[1:]
    shot = None
    if "--screenshot" in args:  # build check: VolCalc.exe DEM.tif --screenshot out.png
        i = args.index("--screenshot")
        shot = args[i + 1]
        del args[i:i + 2]
    run_app(args[0] if args else None, screenshot=shot)
