"""Compatibility import for :mod:`evolis.workflows.math_paper.math_pdf_candidate`."""

import sys

from .workflows.math_paper import math_pdf_candidate as _implementation

sys.modules[__name__] = _implementation
