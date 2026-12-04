"""Compatibility import for :mod:`evolis.workflows.math_paper.math_git_identity`."""

import sys

from .workflows.math_paper import math_git_identity as _implementation

if __name__ == '__main__':
    raise SystemExit(_implementation.main())

sys.modules[__name__] = _implementation
