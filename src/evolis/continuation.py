"""Compatibility import for :mod:`evolis.core.continuation`."""

import sys

from .core import continuation as _implementation

sys.modules[__name__] = _implementation
