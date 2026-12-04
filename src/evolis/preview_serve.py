"""Compatibility import for :mod:`evolis.surfaces.dashboard.preview_serve`."""

import sys

from .surfaces.dashboard import preview_serve as _implementation

sys.modules[__name__] = _implementation
