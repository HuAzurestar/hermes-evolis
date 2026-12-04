"""Compatibility import for :mod:`evolis.workflows.release_promote.promotion_review`."""

import sys

from .workflows.release_promote import promotion_review as _implementation

sys.modules[__name__] = _implementation
