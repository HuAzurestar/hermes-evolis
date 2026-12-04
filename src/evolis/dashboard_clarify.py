"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_clarify`."""

import sys

from .surfaces.dashboard import dashboard_clarify as _implementation

sys.modules[__name__] = _implementation
