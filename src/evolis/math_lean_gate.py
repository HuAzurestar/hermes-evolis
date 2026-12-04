"""Compatibility import for :mod:`evolis.workflows.math_paper.math_lean_gate`."""

import sys

from .workflows.math_paper import math_lean_gate as _implementation

sys.modules[__name__] = _implementation
