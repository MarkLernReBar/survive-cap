#!/usr/bin/env python3
"""Executable proof: ``PYTHONPATH=src python3 examples/demo.py``.

The work lives in :mod:`survive_cap.demo` so the CLI and this script run the
same code. This file only makes the package importable when run from a checkout
without an installed environment.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from survive_cap.demo import run_demo  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(run_demo())
