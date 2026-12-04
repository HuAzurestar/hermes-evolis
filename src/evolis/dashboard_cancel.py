"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_cancel`."""

import sys

from .surfaces.dashboard import dashboard_cancel as _implementation

sys.modules[__name__] = _implementation
