"""Compatibility import for :mod:`evolis.adapters.hermes.tui_control`."""

import sys

from .adapters.hermes import tui_control as _implementation

if __name__ == '__main__':
    raise SystemExit(_implementation.main())

sys.modules[__name__] = _implementation
