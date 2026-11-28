"""Resolve fixed Evolis releases and update the current uv-managed CLI."""

from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, distribution
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

REPOSITORY = 'https://github.com/HuAzurestar/hermes-evolis.git'
PROJECT = 'hermes-evolis'
CHANNELS = {'stable': re.compile(r'(\d+)\.(\d+)'), 'preview': re.compile(r'(\d+)\.(\d+)\.(\d+)')}
OID = re.compile(r'[a-f0-9]{40}')


class UpdateError(Exception):
    """A release channel or safe installation target could not be resolved."""


@dataclass(frozen=True)
class Release:
    tag: str
    commit: str


def package_version(source_dir: Path | None = None) -> str:
    if source_dir is not None:
        # The source launcher must not report a different preinstalled version.
        project = (source_dir.parent / 'pyproject.toml').read_text(encoding='utf-8')
        match = re.search(r'^version\s*=\s*"([^"\r\n]+)"\s*$', project, re.MULTILINE)
        return match[1] if match else 'unknown'
    try:
        return distribution(PROJECT).version
    except PackageNotFoundError:
        return 'unknown'


def releases(output: str) -> dict[str, Release]:
    refs = {}
    for line in output.splitlines():
        sha, _, ref = line.partition('\trefs/tags/')
        if OID.fullmatch(sha) and ref:
            refs[ref] = sha
    latest = {}
    for channel, pattern in CHANNELS.items():
        choices = []
        for tag in refs:
            if match := pattern.fullmatch(tag):
                choices.append((tuple(map(int, match.groups())), tag))
        if choices:
            _, tag = max(choices)
            latest[channel] = Release(tag, refs.get(tag + '^{}', refs[tag]))
    return latest


def check_releases() -> dict[str, Release]:
    env = {**os.environ, 'GIT_TERMINAL_PROMPT': '0', 'GCM_INTERACTIVE': 'Never'}
    try:
        result = subprocess.run(['git', 'ls-remote', '--tags', REPOSITORY], env=env,
                                capture_output=True, text=True, timeout=12, check=False,
                                stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError('Could not check GitHub: verify Git, network and repository read access.') from exc
    if result.returncode:
        raise UpdateError('Could not read the Evolis release tags. Check GitHub access for this private repository.')
    return releases(result.stdout)


def installed_commit() -> str | None:
    try:
        raw = distribution(PROJECT).read_text('direct_url.json')
        source = json.loads(raw or '{}')
        commit = source.get('vcs_info', {}).get('commit_id')
        if source.get('url', '').rstrip('/').removesuffix('.git') == REPOSITORY.removesuffix('.git'):
            return commit if isinstance(commit, str) and OID.fullmatch(commit) else None
    except (PackageNotFoundError, OSError, TypeError, ValueError, AttributeError):
        pass
    return None


def apply_release(release: Release) -> None:
    uv = shutil.which('uv')
    if not uv:
        raise UpdateError('uv is not on PATH. Install with uv or update this installation using its package manager.')
    try:
        tool = subprocess.run([uv, 'tool', 'dir'], capture_output=True, text=True, timeout=5, check=True)
        uv_root = Path(tool.stdout.strip())
        if not uv_root.is_absolute() or Path(sys.prefix).resolve() != (uv_root / PROJECT).resolve():
            raise UpdateError('This CLI is not running from the current uv tool installation. '
                              'Use its package manager; no files were changed.')
        # Pin the exact commit selected from a fixed tag. Never re-resolve a moving name.
        subprocess.run([uv, 'tool', 'install', '--reinstall', f'git+{REPOSITORY}@{release.commit}'], check=True)
        if installed_commit() != release.commit:
            raise UpdateError('uv exited successfully, but the installed commit could not be verified.')
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError('uv could not update the CLI. Check its output and close any process locking the tool.') from exc


def update(channel: str, *, check: bool, source_dir: Path | None = None) -> int:
    release = check_releases().get(channel)
    if release is None:
        raise UpdateError(f'No published {channel} release was found.')
    print(f'Installed: {package_version(source_dir)}; {channel}: {release.tag}')
    if source_dir is None and installed_commit() == release.commit:
        print('Already installed for this channel.')
    elif check:
        print(f'Channel commit: {release.commit} (check only)')
    elif source_dir is not None:
        raise UpdateError('The source checkout is not updated in place. Run the installed evolis command.')
    else:
        apply_release(release)
        print('CLI updated. Running processes keep their loaded code; reopen them to use the new version.')
    return 0
