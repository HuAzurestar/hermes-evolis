"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_assets`."""

import sys

from .surfaces.dashboard import dashboard_assets as _implementation

sys.modules[__name__] = _implementation
