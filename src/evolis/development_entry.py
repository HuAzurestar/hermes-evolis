"""Compatibility import for :mod:`evolis.workflows.development.development_entry`."""

import sys

from .workflows.development import development_entry as _implementation

sys.modules[__name__] = _implementation
