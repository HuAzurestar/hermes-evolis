"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_ready`."""

import sys

from .surfaces.dashboard import dashboard_ready as _implementation

sys.modules[__name__] = _implementation
