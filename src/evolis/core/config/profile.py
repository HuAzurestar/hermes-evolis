"""Hermes Profile identity and Evolis installer ownership."""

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


# Hermes' on-disk identity contract; no config, auth, or .env content is read.
_IDENTITY = ('config.yaml', '.env', 'SOUL.md', 'profile.yaml', 'auth.json', 'state.db')


def dashboard_profiles(data_root: Path) -> dict[str, Path]:
    """List live, canonical Profile directories under one launcher-resolved data root."""
    if not data_root.is_dir() or data_root.resolve() != data_root:
        raise ValueError('Hermes data root is no longer available')
    profiles = {'default': data_root}
    homes = data_root / 'profiles'
    if not homes.is_dir() or homes.resolve() != homes:
        return profiles
    for home in sorted(homes.iterdir()):
        name = home.name
        if name == 'default' or not valid_name(name) or (homes / '.deleted' / name).exists():
            continue
        try:
            if home.is_dir() and home.resolve() == home and any(
                (home / marker).is_file() or (home / marker).is_symlink() for marker in _IDENTITY
            ):
                profiles[name] = home
        except RuntimeError:  # A cyclic alias is not a canonical Profile directory.
            continue
    return profiles
