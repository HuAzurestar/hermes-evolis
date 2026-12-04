"""Compatibility import for :mod:`evolis.core.task_tools`."""

import sys

from .core import task_tools as _implementation

sys.modules[__name__] = _implementation
