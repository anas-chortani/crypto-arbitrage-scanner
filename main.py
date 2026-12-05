"""Backwards-compatible entry point: ``python main.py scan`` == ``arb-scanner scan``."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from arb_scanner.cli import main

if __name__ == "__main__":
    sys.exit(main())
