"""Compatibility import for :mod:`evolis.adapters.hermes.updates`."""

import sys

from .adapters.hermes import updates as _implementation

sys.modules[__name__] = _implementation
