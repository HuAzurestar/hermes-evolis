"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard`."""

import sys

from .surfaces.dashboard import dashboard as _implementation

sys.modules[__name__] = _implementation
