"""Compatibility import for :mod:`evolis.core.trajectory.trajectory_rsi`."""

import sys

from .core.trajectory import trajectory_rsi as _implementation

sys.modules[__name__] = _implementation
