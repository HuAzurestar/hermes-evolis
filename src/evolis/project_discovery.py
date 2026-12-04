"""Compatibility import for :mod:`evolis.core.config.project_discovery`."""

import sys

from .core.config import project_discovery as _implementation

sys.modules[__name__] = _implementation
