"""Compatibility import for :mod:`evolis.core.trajectory.trajectory_stats`."""

import sys

from .core.trajectory import trajectory_stats as _implementation

sys.modules[__name__] = _implementation
