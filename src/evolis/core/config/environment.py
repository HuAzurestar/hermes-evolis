"""Live process environment access; no dotenv loading or config precedence."""

import os
import re
from collections.abc import Iterable, Mapping
from typing import TypeVar, overload

__all__ = [
    'GITHUB_CREDENTIAL_ENV_PREFIX',
    'github_token_reference', 'LAUNCHER_ENV_FILE', 'MASTER_KEY_ENV', 'environment_value',
    'generic_child_env', 'has_environment_override', 'process_environment', 'require_environment_value',
    'selected_environment', 'launcher_env_file', 'INTERNAL_LAUNCHER_ENV_FILE', 'INTERNAL_WAKE_HOST_ID', 'wake_host_id',
]

MASTER_KEY_ENV = 'EVOLIS_SECRET_MASTER_KEY'
GITHUB_CREDENTIAL_ENV_PREFIX = 'EVOLIS_GITHUB_TOKEN_'
_GITHUB_CREDENTIAL_REF = re.compile(GITHUB_CREDENTIAL_ENV_PREFIX + r'[A-Z][A-Z0-9_]{0,63}', re.ASCII)


def github_token_reference(value: object) -> bool:
    """Recognize a project GitHub credential environment name, never its value."""
    return isinstance(value, str) and bool(_GITHUB_CREDENTIAL_REF.fullmatch(value))
LAUNCHER_ENV_FILE = 'EVOLIS_LAUNCHER_ENV_FILE'
INTERNAL_LAUNCHER_ENV_FILE = '_EVOLIS_INTERNAL_LAUNCHER_ENV_FILE'
INTERNAL_WAKE_HOST_ID = '_EVOLIS_INTERNAL_WAKE_HOST_ID'

_Default = TypeVar('_Default')


@overload
def environment_value(name: str) -> str | None: ...


@overload
def environment_value(name: str, default: _Default) -> str | _Default: ...


def environment_value(name: str, default: _Default | None = None) -> str | _Default | None:
    """Read a value at call time, using the default only when absent."""
    return os.environ.get(name, default)


def require_environment_value(name: str) -> str:
    """Read a required value, raising KeyError when absent."""
    return os.environ[name]


def process_environment() -> dict[str, str]:
    """Copy the live environment without filtering; prefer child helpers for subprocesses."""
    return dict(os.environ)


def launcher_env_file() -> str | None:
    """Read the explicit launcher handoff, with compatibility for old parents."""
    return environment_value(INTERNAL_LAUNCHER_ENV_FILE, environment_value(LAUNCHER_ENV_FILE))


def wake_host_id() -> str:
    """Prefer the internal host identity; an explicit empty value disables the legacy alias."""
    return environment_value(INTERNAL_WAKE_HOST_ID, environment_value('EVOLIS_WAKE_HOST_ID', ''))


def selected_environment(names: Iterable[str]) -> dict[str, str]:
    """Copy only the named variables that are present (including empty values)."""
    return {name: value for name in names if (value := environment_value(name)) is not None}


def has_environment_override(*, prefixes: tuple[str, ...], names: Iterable[str]) -> bool:
    """Check variable names case-insensitively without reading their values."""
    return any(key.upper().startswith(prefixes) or key.upper() in names for key in os.environ)


def generic_child_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy the supplied or live environment without the vault master key."""
    if source is None:
        source = os.environ
    return {key: value for key, value in source.items() if key.upper() != MASTER_KEY_ENV}
