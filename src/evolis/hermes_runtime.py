"""Compatibility import for :mod:`evolis.adapters.hermes.hermes_runtime`."""

import sys

from .adapters.hermes import hermes_runtime as _implementation

sys.modules[__name__] = _implementation
