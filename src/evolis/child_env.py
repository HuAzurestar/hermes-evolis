"""Compatibility import for :mod:`evolis.adapters.hermes.child_env`."""

import sys

from .adapters.hermes import child_env as _implementation

sys.modules[__name__] = _implementation
