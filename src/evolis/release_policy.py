"""Compatibility import for :mod:`evolis.workflows.release_promote.release_policy`."""

import sys

from .workflows.release_promote import release_policy as _implementation

sys.modules[__name__] = _implementation
