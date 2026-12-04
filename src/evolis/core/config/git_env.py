"""Sanitized inherited environment for the Git connector."""

import os

__all__ = ['git_child_env']


def git_child_env() -> dict[str, str]:
    """Prevent inherited Git redirection or forwarding Evolis vault credentials."""
    return {key: value for key, value in os.environ.items()
            if key.upper() != 'EVOLIS_SECRET_MASTER_KEY'
            and not key.upper().startswith(('GIT_', 'EVOLIS_GITHUB_TOKEN_'))}
