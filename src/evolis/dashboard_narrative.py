"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_narrative`."""

import sys

from .surfaces.dashboard import dashboard_narrative as _implementation

sys.modules[__name__] = _implementation
