"""Thin wrapper: python tests/make_synthetic.py OUT_DIR"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from volcalc.synthetic import *  # noqa: F401,F403,E402
from volcalc.synthetic import main  # noqa: E402

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "sample_data")
