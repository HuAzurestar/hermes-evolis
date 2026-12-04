"""Compatibility import for :mod:`evolis.core.run_store`."""

import sys

from .core import run_store as _implementation

sys.modules[__name__] = _implementation
