#!/usr/bin/env python3
"""AI 影視剪輯工廠 entry point. Usage: python vf.py <command> (see `python vf.py -h`)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from factory.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
