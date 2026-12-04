"""Compatibility import for :mod:`evolis.connectors.multica.multica_integration`."""

import sys

from .connectors.multica import multica_integration as _implementation

sys.modules[__name__] = _implementation
