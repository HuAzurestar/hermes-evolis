"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_rsi`."""

import sys

from .surfaces.dashboard import dashboard_rsi as _implementation

sys.modules[__name__] = _implementation
