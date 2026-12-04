"""Compatibility import for :mod:`evolis.adapters.hermes.clarify_wake`."""

import sys

from .adapters.hermes import clarify_wake as _implementation

sys.modules[__name__] = _implementation
