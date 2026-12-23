"""Read-only wake dispatcher diagnostics, independent of the inspecting CLI version."""

import json
import math
import os
import re
import stat
from pathlib import Path
from time import monotonic

from ...core.config.profile import PLUGIN_ID  # noqa: TID252 - relocatable Hermes payload

__all__ = ['heartbeat_versions', 'lease_status', 'version_warning']

_RECEIPT_LIMIT = 1024 * 1024
_LEASE_LIMIT = 1024
_VERSION = re.compile(r'[0-9]{1,10}(?:\.[0-9]{1,10}){2}(?:\.post[0-9]{14}\+g[0-9a-f]{3})?')


def _read(path: Path, limit: int) -> dict:
    try:
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            return {}
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        with os.fdopen(os.open(path, flags), 'rb') as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return {}
            raw = stream.read(limit + 1)
        obj = json.loads(raw) if len(raw) <= limit else None
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, RuntimeError, OverflowError):
        return {}


def _version(value: object) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def _installed(plugin: Path) -> str | None:
    receipt = _read(plugin / '.evolis-version.json', _RECEIPT_LIMIT)
    files = receipt.get('files')
    if receipt.get('schema') != 'evolis.plugin-version/v1' or not isinstance(files, dict):
        return None
    if not all(isinstance(files.get(name), str) and re.fullmatch(r'[a-f0-9]{64}', files[name])
               for name in ('plugin.yaml', '__init__.py')):
        return None
    return _version(receipt.get('version'))


# The relocated Hermes payload lives directly under plugins/evolis. Pin its receipt
# at module load, never from the CLI distribution or a new receipt on a later tick.
_LOADED_VERSION = _installed(Path(__file__).resolve().parents[2])


def heartbeat_versions(profile: Path) -> dict:
    return {'running_plugin_version': _LOADED_VERSION,
            'installed_plugin_version': _installed(profile / 'plugins' / PLUGIN_ID)}


def version_warning(status: dict) -> str | None:
    running, installed = status.get('running_plugin_version'), status.get('installed_plugin_version')
    if not running or not installed:
        return 'plugin_version_unverified'
    return 'plugin_version_mismatch' if running != installed else None


def lease_status(profile: Path, lease_seconds: float) -> dict:
    """Check the current disk receipt even when the owner predates this diagnostic."""
    state = _read(profile / 'evolis' / 'wake.lease', _LEASE_LIMIT)
    pid, heartbeat = state.get('pid'), state.get('heartbeat')
    try:
        if type(pid) is not int or pid <= 0 or isinstance(heartbeat, bool):
            raise ValueError
        if not isinstance(heartbeat, (int, float)) or not math.isfinite(heartbeat):
            raise ValueError
        age = monotonic() - heartbeat
    except (ValueError, OverflowError):
        return {'live': False, 'reason': 'heartbeat_unavailable'}
    status = dict(pid=pid, heartbeat_age_seconds=age, live=0 <= age < lease_seconds,
                  handoff=state.get('handoff') is True,
                  running_plugin_version=_version(state.get('running_plugin_version')),
                  installed_plugin_version=_installed(profile / 'plugins' / PLUGIN_ID))
    if state.get('daemon') is True:
        status['owner_kind'] = 'daemon'
    elif status['live'] and not status['handoff'] and (warning := version_warning(status)):
        status.update(warning=warning, action='Verify the plugin installation and restart the host Gateway.')
    return status
