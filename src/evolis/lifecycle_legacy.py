"""Compatibility import for :mod:`evolis.adapters.hermes.lifecycle_legacy`."""

import sys

from .adapters.hermes import lifecycle_legacy as _implementation

sys.modules[__name__] = _implementation
