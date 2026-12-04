"""Compatibility import for :mod:`evolis.core.secrets.env_secrets`."""

import sys

from .core.secrets import env_secrets as _implementation

sys.modules[__name__] = _implementation
