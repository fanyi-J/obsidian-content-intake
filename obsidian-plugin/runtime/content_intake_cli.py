#!/usr/bin/env python3
"""Stable CLI boundary for content-intake.

The legacy `content_intake.py` entry remains supported for existing installs.
"""

from content_intake import main


if __name__ == "__main__":
    raise SystemExit(main())
