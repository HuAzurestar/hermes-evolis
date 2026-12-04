"""Compatibility import for :mod:`evolis.core.trajectory.trajectory`."""

import sys

from .core.trajectory import trajectory as _implementation

sys.modules[__name__] = _implementation
