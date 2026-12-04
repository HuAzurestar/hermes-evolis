"""Compatibility import for :mod:`evolis.adapters.hermes.lifecycle_payload`."""

import sys

from .adapters.hermes import lifecycle_payload as _implementation

sys.modules[__name__] = _implementation
