"""Compatibility import for :mod:`evolis.core.config.project_context`."""

import sys

from .core.config import project_context as _implementation

sys.modules[__name__] = _implementation
