"""Compatibility import for :mod:`evolis.connectors.git.git_experiment`."""

import sys

from .connectors.git import git_experiment as _implementation

sys.modules[__name__] = _implementation
