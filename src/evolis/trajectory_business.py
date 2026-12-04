"""Compatibility import for :mod:`evolis.core.trajectory.trajectory_business`."""

import sys

from .core.trajectory import trajectory_business as _implementation

sys.modules[__name__] = _implementation
