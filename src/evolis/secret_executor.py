"""Compatibility import for :mod:`evolis.core.secrets.secret_executor`."""

import sys

from .core.secrets import secret_executor as _implementation

sys.modules[__name__] = _implementation
