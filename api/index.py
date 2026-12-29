"""Vercel starts here. The bot itself is cineplex_cloud.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import cineplex_cloud  # noqa: E402


class handler(cineplex_cloud.handler()):
    pass
