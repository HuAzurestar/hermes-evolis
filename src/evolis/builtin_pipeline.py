"""Compatibility import for :mod:`evolis.workflows.development.builtin_pipeline`."""

import sys

from .workflows.development import builtin_pipeline as _implementation

sys.modules[__name__] = _implementation
