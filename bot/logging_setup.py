"""Logging setup shared by the CLI and the workflows."""

from __future__ import annotations

import logging
import os
import sys


def setup_logging(level: str | None = None) -> None:
    """Configure root logging once. Level comes from LOG_LEVEL (default INFO)."""
    raw = str(level or os.environ.get("LOG_LEVEL") or "INFO").strip().upper()
    numeric = getattr(logging, raw, logging.INFO)
    if not isinstance(numeric, int):
        numeric = logging.INFO
    root = logging.getLogger()
    root.setLevel(numeric)
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S"))
        root.addHandler(handler)
    # requests/urllib3 are noisy at DEBUG; keep them quiet unless asked.
    if numeric > logging.DEBUG:
        logging.getLogger("urllib3").setLevel(logging.WARNING)
