"""Compatibility import for :mod:`evolis.adapters.hermes.await_tool`."""

import sys

from .adapters.hermes import await_tool as _implementation

sys.modules[__name__] = _implementation
