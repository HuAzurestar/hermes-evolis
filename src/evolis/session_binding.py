"""Compatibility import for :mod:`evolis.core.session_binding`."""

import sys

from .core import session_binding as _implementation

sys.modules[__name__] = _implementation
