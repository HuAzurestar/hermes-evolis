"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_interaction`."""

import sys

from .surfaces.dashboard import dashboard_interaction as _implementation

sys.modules[__name__] = _implementation
