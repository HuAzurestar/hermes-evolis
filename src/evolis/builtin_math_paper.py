"""Compatibility import for :mod:`evolis.workflows.math_paper.builtin_math_paper`."""

import sys

from .workflows.math_paper import builtin_math_paper as _implementation

sys.modules[__name__] = _implementation
