"""Compatibility import for :mod:`evolis.workflows.development.landing`."""

import sys

from .workflows.development import landing as _implementation

sys.modules[__name__] = _implementation
