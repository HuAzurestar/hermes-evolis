"""Compatibility import for :mod:`evolis.adapters.hermes.external_await`."""

import sys

from .adapters.hermes import external_await as _implementation

sys.modules[__name__] = _implementation
