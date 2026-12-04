"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_projects`."""

import sys

from .surfaces.dashboard import dashboard_projects as _implementation

sys.modules[__name__] = _implementation
