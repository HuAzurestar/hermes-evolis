"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_updates`."""

import sys

from .surfaces.dashboard import dashboard_updates as _implementation

sys.modules[__name__] = _implementation
