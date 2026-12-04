"""Compatibility import for :mod:`evolis.adapters.hermes.external_wake_cli`."""

import sys

from .adapters.hermes import external_wake_cli as _implementation

sys.modules[__name__] = _implementation
