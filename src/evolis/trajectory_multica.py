"""Compatibility import for :mod:`evolis.connectors.multica.trajectory_multica`."""

import sys

from .connectors.multica import trajectory_multica as _implementation

sys.modules[__name__] = _implementation
