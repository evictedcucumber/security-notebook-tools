"""Helpers shared by the render, format and DataFrame transform modules."""

from __future__ import annotations

import logging
import os
import warnings

_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__)) + os.sep


def warn_user(log: logging.Logger, message: str) -> None:
    """Log ``message`` at WARNING and warn the caller, attributed to the first frame outside us.

    ``message`` must hold counts and names the caller gave, never result values.
    """
    log.warning("%s", message)
    warnings.warn(message, skip_file_prefixes=(_PACKAGE_DIR,))
