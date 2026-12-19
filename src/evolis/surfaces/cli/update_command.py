"""Install a pinned CLI release and verify the package actually left on disk."""

import sys
from pathlib import Path

from packaging.version import InvalidVersion, Version

from evolis.adapters.hermes import updates

__all__ = ['install']


def _installed_version() -> Version:
    try:
        return Version(updates.package_version())
    except (OSError, InvalidVersion, TypeError) as exc:
        raise updates.UpdateError('Cannot verify the installed CLI version. Check `uv tool list`.') from exc


def _verify(release: updates.Release) -> Version:
    installed = _installed_version()
    if installed != release.version or updates.installed_commit() != release.commit:
        raise updates.UpdateError(
            f'Installed CLI {installed} does not match {release.version} at {release.commit}. '
            'Check `uv tool list` before restarting any running processes.'
        )
    return installed


def install(channel: str, source_dir: Path | None) -> int:
    if source_dir is not None:
        raise updates.UpdateError('The source checkout is not updated in place. Run the installed evolis command.')
    release = updates.check_releases(include_test=channel == 'test').get(channel)
    if release is None:
        raise updates.UpdateError(f'No published {channel} release was found.')
    current = _installed_version()
    # Keep installer progress with uv on stderr; --check is the read-only stdout path.
    sys.stderr.write(f'Installed: {current}; {channel}: {release.tag} (package {release.version})\n')
    if updates.installed_commit() == release.commit:
        _verify(release)
        sys.stderr.write('Already installed for this channel.\n')
        return 0
    # check_releases already verifies the test tag against its commit and develop.
    if channel == 'test':
        if release.version <= current:
            raise updates.UpdateError('The test release is not newer than the installed CLI.')
    elif updates.remote_version(release.commit) != release.version:
        raise updates.UpdateError('The fixed tag does not match the package version at its commit. Not installed.')
    if release.version < current:
        sys.stderr.write(f'Warning: switching to {channel} will downgrade the CLI to {release.version}.\n')
    log = updates.apply_release(release)
    if log is not None:
        sys.stderr.write(f'Update queued until this CLI exits. Verify completion in: {log}\n'
                         f'Then check `evolis --version` for {release.version}.\n')
        return 0
    installed = _verify(release)
    sys.stderr.write(f'CLI updated: {current} -> {installed} (verified commit {release.commit}).\n'
                     'Running processes still use their loaded code. Refresh managed Profile components with '
                     '`evolis install --profile NAME`, then use Hermes gateway hot reload (reload-plugins). '
                     'If reload is unavailable, restart Hermes only when idle.\n')
    return 0
