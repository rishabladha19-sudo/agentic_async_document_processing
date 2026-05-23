#!/usr/bin/env python3
"""Backward-compatible launcher; prefer `scripts/interactive_cli.py`."""

from __future__ import annotations

import runpy
from pathlib import Path

_here = Path(__file__).resolve().parent
runpy.run_path(str(_here / "interactive_cli.py"), run_name="__main__")
