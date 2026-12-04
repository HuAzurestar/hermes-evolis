"""Compatibility import for :mod:`evolis.core.assets.asset_install`."""

import sys

from .core.assets import asset_install as _implementation

sys.modules[__name__] = _implementation
