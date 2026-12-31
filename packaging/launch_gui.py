"""PyInstaller entry point for VolCalc.exe (windowed)."""
import multiprocessing
import sys

if __name__ == "__main__":
    multiprocessing.freeze_support()
    if "--check-imports" in sys.argv:  # build check: can the GUI's modules load? (exit code 0/1, no window)
        try:
            import volcalc.gui.app  # noqa: F401
            import volcalc.gui.map_view  # noqa: F401
            import volcalc.cleanup  # noqa: F401
            import volcalc.gui.cleanup_dialog  # noqa: F401
            import volcalc.gui.pcedit_dialog  # noqa: F401
            import volcalc.pcedit  # noqa: F401
            import volcalc.gui.viewer  # noqa: F401
            import volcalc.gui.flow  # noqa: F401
            import volcalc.models  # noqa: F401
            import volcalc.ortho  # noqa: F401
        except Exception:  # noqa: BLE001
            import traceback

            with open(sys.argv[sys.argv.index("--check-imports") + 1], "w") as f:
                traceback.print_exc(file=f)
            sys.exit(1)
        sys.exit(0)
    from volcalc.gui.app import run_app

    args = sys.argv[1:]
    shot = None
    if "--screenshot" in args:  # build check: VolCalc.exe DEM.tif --screenshot out.png
        i = args.index("--screenshot")
        shot = args[i + 1]
        del args[i:i + 2]
    run_app(args[0] if args else None, screenshot=shot)
