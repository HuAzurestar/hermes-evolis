"""Compatibility import for :mod:`evolis.core.config.profile`."""

import sys

from .core.config import profile as _implementation

sys.modules[__name__] = _implementation
