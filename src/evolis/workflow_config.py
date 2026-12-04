"""Compatibility import for :mod:`evolis.core.config.workflow_config`."""

import sys

from .core.config import workflow_config as _implementation

sys.modules[__name__] = _implementation
