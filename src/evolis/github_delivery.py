"""Compatibility import for :mod:`evolis.connectors.github.github_delivery`."""

import sys

from .connectors.github import github_delivery as _implementation

sys.modules[__name__] = _implementation
