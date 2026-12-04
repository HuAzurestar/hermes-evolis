"""Compatibility import for :mod:`evolis.surfaces.dashboard.dashboard_multica`."""

import sys

from .surfaces.dashboard import dashboard_multica as _implementation

sys.modules[__name__] = _implementation
