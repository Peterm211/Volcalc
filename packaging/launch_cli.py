"""PyInstaller entry point for volcalc-cli.exe (console)."""
import multiprocessing

if __name__ == "__main__":
    multiprocessing.freeze_support()
    from volcalc.cli import main

    main()
