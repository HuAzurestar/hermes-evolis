"""Compatibility import for :mod:`evolis.core.interaction`."""

import sys

from .core import interaction as _implementation

sys.modules[__name__] = _implementation
