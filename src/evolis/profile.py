"""Identity and ownership of a managed Evolis Profile (no runtime dependencies)."""

import os
from pathlib import Path
import re

DEFAULT_PROFILE = 'evolis'
PLUGIN_ID = 'evolis'
OWNER_FILE = '.evolis-install.json'
OWNER = b'{"owner":"hermes-evolis","schema":1}\n'


def valid_name(name: str) -> bool:
    return re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', name) is not None


def validate_managed_name(name: str) -> None:
    if not valid_name(name):
        raise ValueError('expected a valid Hermes profile name')
    if name == 'default':
        raise ValueError("the Hermes 'default' Profile cannot be managed by Evolis")
    if os.name == 'nt' and re.fullmatch(r'(?:aux|con|nul|prn|com[1-9]|lpt[1-9])', name):
        raise ValueError('the Profile name is a reserved Windows device name')


def is_managed(home: Path) -> bool:
    marker = home / OWNER_FILE
    return home.is_dir() and not marker.is_symlink() and marker.is_file() and marker.read_bytes() == OWNER


def managed_profile_roots(home: Path) -> tuple[Path, ...]:
    """Discover canonical managed siblings of a launcher-resolved Profile."""
    home = home.resolve()
    if home.parent.name != 'profiles':
        return ()
    roots = []
    for candidate in sorted(home.parent.iterdir()):
        if candidate == home:
            continue
        try:
            validate_managed_name(candidate.name)
            config = candidate / 'config.yaml'
            if candidate.resolve() == candidate and config.is_file() and config.resolve() == config and is_managed(candidate):
                roots.append(candidate)
        except (OSError, ValueError, RuntimeError):
            continue
    return tuple(roots)