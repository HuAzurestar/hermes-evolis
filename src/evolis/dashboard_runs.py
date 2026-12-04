"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_runs`."""

import sys

from .surfaces.dashboard import dashboard_runs as _implementation

sys.modules[__name__] = _implementation
