"""Compatibility import for :mod:`evolis.connectors.git.workspace`."""

import sys

from .connectors.git import workspace as _implementation

sys.modules[__name__] = _implementation
