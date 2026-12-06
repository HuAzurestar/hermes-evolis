"""Sanitized inherited environment for the Git connector."""

from .environment import GITHUB_CREDENTIAL_ENV_PREFIX, generic_child_env

__all__ = ['git_child_env']


def git_child_env() -> dict[str, str]:
    """Prevent inherited Git redirection or forwarding Evolis vault credentials."""
    return {key: value for key, value in generic_child_env().items()
            if not key.upper().startswith(('GIT_', GITHUB_CREDENTIAL_ENV_PREFIX))}
