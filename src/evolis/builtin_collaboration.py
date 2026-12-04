"""Compatibility import for :mod:`evolis.workflows.development.builtin_collaboration`."""

import sys

from .workflows.development import builtin_collaboration as _implementation

sys.modules[__name__] = _implementation
