"""Compatibility import for :mod:`evolis.core.run_events`."""

import sys

from .core import run_events as _implementation

sys.modules[__name__] = _implementation
