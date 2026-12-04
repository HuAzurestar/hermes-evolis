"""Compatibility import for :mod:`evolis.adapters.hermes.clarify`."""

import sys

from .adapters.hermes import clarify as _implementation

sys.modules[__name__] = _implementation
