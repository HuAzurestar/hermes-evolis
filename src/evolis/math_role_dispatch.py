"""Compatibility import for :mod:`evolis.workflows.math_paper.math_role_dispatch`."""

import sys

from .workflows.math_paper import math_role_dispatch as _implementation

sys.modules[__name__] = _implementation
