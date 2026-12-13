"""Model a recipient checkout independently of the pack runner's Git settings."""

from functools import wraps
import os
from unittest.mock import patch

__all__ = ['clean_recipient_env']


def clean_recipient_env(test):
    @wraps(test)
    def isolated(*args, **kwargs):
        with patch.dict(os.environ):
            for key in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM'):
                os.environ.pop(key, None)
            return test(*args, **kwargs)

    return isolated
