"""Compatibility import for :mod:`evolis.adapters.hermes.trajectory_hermes`."""

import sys

from .adapters.hermes import trajectory_hermes as _implementation

sys.modules[__name__] = _implementation
