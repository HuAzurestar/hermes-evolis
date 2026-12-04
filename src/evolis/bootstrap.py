"""Compatibility import for :mod:`evolis.surfaces.cli.bootstrap`."""

import sys

from .surfaces.cli import bootstrap as _implementation

sys.modules[__name__] = _implementation
