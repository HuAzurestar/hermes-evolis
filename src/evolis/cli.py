"""Compatibility import for :mod:`evolis.surfaces.cli.cli`."""

import sys

from .surfaces.cli import cli as _implementation

if __name__ == "__main__":
    raise SystemExit(_implementation.main())

sys.modules[__name__] = _implementation
