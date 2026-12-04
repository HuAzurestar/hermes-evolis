"""Compatibility import for :mod:`evolis.core.run_cancel`."""

import sys

from .core import run_cancel as _implementation

sys.modules[__name__] = _implementation
