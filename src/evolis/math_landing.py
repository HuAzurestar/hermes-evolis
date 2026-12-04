"""Compatibility import for :mod:`evolis.workflows.math_paper.math_landing`."""

import sys

from .workflows.math_paper import math_landing as _implementation

sys.modules[__name__] = _implementation
