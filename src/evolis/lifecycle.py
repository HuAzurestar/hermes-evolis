"""Compatibility import for :mod:`evolis.adapters.hermes.lifecycle`."""

import sys

from .adapters.hermes import lifecycle as _implementation

sys.modules[__name__] = _implementation
