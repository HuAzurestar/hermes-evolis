"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_layout`."""

import sys

from .surfaces.dashboard import dashboard_layout as _implementation

sys.modules[__name__] = _implementation
