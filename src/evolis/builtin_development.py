"""Compatibility import for :mod:`evolis.workflows.development.builtin_development`."""

import sys

from .workflows.development import builtin_development as _implementation

sys.modules[__name__] = _implementation
