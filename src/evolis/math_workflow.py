"""Compatibility import for :mod:`evolis.workflows.math_paper.math_workflow`."""

import sys

from .workflows.math_paper import math_workflow as _implementation

sys.modules[__name__] = _implementation
