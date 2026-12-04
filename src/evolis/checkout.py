"""Compatibility import for :mod:`evolis.core.checkout`."""

import sys

from .core import checkout as _implementation

sys.modules[__name__] = _implementation
