#!/usr/bin/env python3
from pathlib import Path
import runpy
import sys

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src" / "polybot"
sys.path.insert(0, str(SRC))

runpy.run_path(str(SRC / "btc_paper_adapter.py"), run_name="__main__")
