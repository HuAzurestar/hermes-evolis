"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_preview`."""

import sys

from .surfaces.dashboard import dashboard_preview as _implementation

sys.modules[__name__] = _implementation
