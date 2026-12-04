"""Compatibility import for :mod:`evolis.connectors.multica.multica_intake`."""

import sys

from .connectors.multica import multica_intake as _implementation

sys.modules[__name__] = _implementation
