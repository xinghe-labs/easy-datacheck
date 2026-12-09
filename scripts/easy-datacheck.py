#!/usr/bin/env python3
"""Portable, dependency-free entrypoint for easy-datacheck (Python >= 3.9)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lib.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
