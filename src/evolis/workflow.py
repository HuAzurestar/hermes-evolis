"""Compatibility import for :mod:`evolis.core.workflow`."""

import sys

from .core import workflow as _implementation

sys.modules[__name__] = _implementation
