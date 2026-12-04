"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_trajectory`."""

import sys

from .surfaces.dashboard import dashboard_trajectory as _implementation

sys.modules[__name__] = _implementation
