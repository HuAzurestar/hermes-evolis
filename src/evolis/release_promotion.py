"""Compatibility import for :mod:`evolis.workflows.release_promote.release_promotion`."""

import sys

from .workflows.release_promote import release_promotion as _implementation

sys.modules[__name__] = _implementation
