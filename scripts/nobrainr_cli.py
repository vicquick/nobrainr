#!/usr/bin/env python3
"""Standalone launcher for the zero-dependency nobrainr CLI client."""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from nobrainr.client_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
