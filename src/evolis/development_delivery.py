"""Compatibility import for :mod:`evolis.workflows.development.development_delivery`."""

import sys

from .workflows.development import development_delivery as _implementation

sys.modules[__name__] = _implementation
