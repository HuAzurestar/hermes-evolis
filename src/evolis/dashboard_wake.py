"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_wake`."""

import sys

from .surfaces.dashboard import dashboard_wake as _implementation

sys.modules[__name__] = _implementation
