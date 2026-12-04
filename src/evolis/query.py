"""Compatibility import for :mod:`evolis.core.query`."""

import sys

from .core import query as _implementation

sys.modules[__name__] = _implementation
