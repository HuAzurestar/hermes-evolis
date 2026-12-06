"""Fetch exact GitHub commits into a private bare cache; expose only read-only asset values."""

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from evolis.core.assets.github_resolver import AssetObject, AssetResolutionError, GitHubAssetRef, GitHubAssetResolver
from evolis.core.config import git_child_env

from .workspace import run_local_git_bytes

__all__ = ['GitHubAssetCache', 'github_asset_resolver']

_SHA = re.compile(rb'[0-9a-f]{40}')
_VERSION = re.compile(r'(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)', re.ASCII)
_MAX_BYTES = 32 * 1024 * 1024
_MAX_FILES = 4096
_REGULAR_MODES = {b'100644', b'100755'}


def _github_url(repository: str) -> str:
    return f'https://github.com/{repository}.git'


@dataclass(frozen=True)
class _Entry:
    kind: Literal['blob', 'tree']
    sha: str
    name: str


def _entry(record: bytes) -> _Entry:
    meta, sep, name = record.partition(b'\t')
    mode, _, sha = meta.partition(b' ')
    kind, _, sha = sha.partition(b' ')
    if not sep or not _SHA.fullmatch(sha):
        raise AssetResolutionError('Invalid Git tree entry.')
    if (mode, kind) == (b'040000', b'tree'):
        object_kind: Literal['blob', 'tree'] = 'tree'
    elif mode in _REGULAR_MODES and kind == b'blob':
        object_kind = 'blob'
    else:
        raise AssetResolutionError('Assets must not contain symlinks, gitlinks, or special entries.')
    try:
        return _Entry(object_kind, sha.decode('ascii'), name.decode('utf-8'))
    except UnicodeError:
        raise AssetResolutionError('Git asset filenames must be UTF-8.') from None


def _entries(output: bytes) -> list[_Entry]:
    if not output:
        return []
    records = output.split(b'\0')
    if records[-1] or len(records) > _MAX_FILES + 1:
        raise AssetResolutionError('Invalid or oversized Git asset tree.')
    return [_entry(record) for record in records[:-1]]


def _tag_oids(output: bytes, tags: tuple[bytes, ...]) -> dict[bytes, str]:
    allowed = {*tags, *(tag + b'^{}' for tag in tags)}
    rows: dict[bytes, str] = {}
    for row in output.splitlines():
        oid, sep, tag = row.partition(b'\t')
        if not sep or tag not in allowed or tag in rows or not _SHA.fullmatch(oid):
            raise AssetResolutionError('Invalid GitHub tag advertisement.')
        rows[tag] = oid.decode('ascii')
    if any(tag not in rows and tag + b'^{}' in rows for tag in tags):
        raise AssetResolutionError('GitHub reported a peeled tag without its tag object.')
    return rows


class GitHubAssetCache:
    """Caller-owned cache root. Keep it private and treat its Git data as trusted local state.

    Only read-only mappings and bytes leave the cache. Git never checks out files,
    initializes submodules, or invokes content. A complete shallow commit cache is
    installed atomically; readers never see a partially populated repository.
    """

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        env = git_child_env()
        path = os.pathsep.join(entry for entry in os.get_exec_path(env) if Path(entry).is_absolute())
        git = shutil.which('git', path=path)
        if git is None or not Path(git).is_absolute():
            raise AssetResolutionError('Git is unavailable on the trusted executable search path.')
        self._git = git
        self._env = {**env, 'PATH': path, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                     'GIT_ASKPASS': '', 'GIT_NO_REPLACE_OBJECTS': '1', 'GIT_OPTIONAL_LOCKS': '0',
                     'GIT_CEILING_DIRECTORIES': str(self._root)}

    def _run(self, cwd: Path, *args: str, remote: bool = False) -> bytes:
        command = ('--no-pager', '--literal-pathspecs', '-c', 'http.followRedirects=false',
                   '-c', 'credential.helper=', '-c', 'core.hooksPath=' + os.devnull,
                   '-c', 'fetch.fsckObjects=true', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false')
        try:
            result = run_local_git_bytes(cwd, self._git, *command, *args, env=self._env, https_only=remote)
        except (OSError, subprocess.SubprocessError):
            raise AssetResolutionError('Unable to run Git for the asset cache.') from None
        if result.returncode:
            raise AssetResolutionError(f'Git {args[0]} failed for the asset cache (exit {result.returncode}).')
        return result.stdout

    def _require_commit(self, directory: Path, commit: str) -> None:
        if self._run(directory, 'cat-file', '-t', commit) != b'commit\n':
            raise AssetResolutionError('The pinned Git object is not a commit.')

    def _snapshot(self, ref: GitHubAssetRef) -> Path:
        key = hashlib.sha256(f'{ref.repository}@{ref.commit_sha}'.encode('ascii')).hexdigest()
        destination = self._root / key
        if not destination.exists() and not destination.is_symlink():
            self._fetch(ref, destination)
        if destination.is_symlink() or not destination.is_dir():
            raise AssetResolutionError('Invalid Git asset cache entry.')
        self._require_commit(destination, ref.commit_sha)
        return destination

    def _fetch(self, ref: GitHubAssetRef, destination: Path) -> None:
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='.fetch-', dir=self._root) as scratch:
            stage = Path(scratch)
            self._run(stage, 'init', '--bare', '--template=', '--object-format=sha1')
            self._run(stage, 'fetch', '--depth=1', '--no-tags', '--no-recurse-submodules', '--no-auto-maintenance',
                      '--no-write-fetch-head', '--', _github_url(ref.repository), ref.commit_sha, remote=True)
            self._require_commit(stage, ref.commit_sha)
            try:
                stage.rename(destination)
            except OSError:
                if destination.is_symlink() or not destination.is_dir():
                    raise  # Only tolerate another writer publishing this cache key.

    def _blob(self, snapshot: Path, sha: str, remaining: int) -> bytes:
        size = self._run(snapshot, 'cat-file', '-s', sha).strip()
        if not size.isdigit() or len(size) > len(str(_MAX_BYTES)) or int(size) > remaining:
            raise AssetResolutionError('Git asset exceeds the read size limit.')
        data = self._run(snapshot, 'cat-file', 'blob', sha)
        if len(data) != int(size):
            raise AssetResolutionError('Invalid cached Git blob size.')
        return data

    def _files(self, snapshot: Path, entries: list[_Entry], ref: GitHubAssetRef) -> dict[str, bytes]:
        files: dict[str, bytes] = {}
        remaining = _MAX_BYTES
        for entry in entries:
            # Validate every descendant, including empty directories.
            GitHubAssetRef(ref.repository, ref.commit_sha, entry.name)
            if entry.kind == 'tree':
                continue
            if entry.name in files:
                raise AssetResolutionError('Duplicate Git asset filename.')
            data = self._blob(snapshot, entry.sha, remaining)
            files[entry.name] = data
            remaining -= len(data)
        return files

    def read(self, reference: GitHubAssetRef) -> AssetObject:
        """Read the exact object mode, bytes, and object ID, without a checkout."""
        try:
            snapshot = self._snapshot(reference)
            targets = _entries(self._run(snapshot, 'ls-tree', '--full-tree', '-z', reference.commit_sha,
                                         '--', reference.path))
            if len(targets) != 1 or targets[0].name != reference.path:
                raise AssetResolutionError('Asset path does not exist at the pinned commit.')
            target = targets[0]
            if target.kind == 'blob':
                files = {target.name.rsplit('/', 1)[-1]: self._blob(snapshot, target.sha, _MAX_BYTES)}
            else:
                entries = _entries(self._run(snapshot, 'ls-tree', '-rtz', target.sha))
                files = self._files(snapshot, entries, reference)
            return AssetObject(reference, target.kind, target.sha, files)
        except OSError:
            raise AssetResolutionError('Could not access the local Git asset cache.') from None

    def pin_version(self, repository: str, path: str, version: str) -> GitHubAssetRef:
        """Select an exact tag, then pin its advertised peeled object ID (never a branch)."""
        ref = GitHubAssetRef(repository, '0' * 40, path)
        if not _VERSION.fullmatch(version):
            raise AssetResolutionError('Expected a release version in X.Y.Z form.')
        scoped, global_tag = f'refs/tags/{path}/v{version}', f'refs/tags/v{version}'
        tags = (scoped.encode('ascii'), global_tag.encode('ascii'))
        try:
            self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
            # A fresh empty working directory keeps ls-remote out of caller repository config.
            with TemporaryDirectory(prefix='.tags-', dir=self._root) as directory:
                cwd = Path(directory)
                self._run(cwd, 'check-ref-format', scoped)
                output = self._run(cwd, 'ls-remote', '--tags', '--', _github_url(ref.repository),
                                   scoped, scoped + '^{}', global_tag, global_tag + '^{}', remote=True)
            return self._pin_tag(ref, tags, output)
        except OSError:
            raise AssetResolutionError('Could not access the local Git asset cache.') from None

    def _pin_tag(self, ref: GitHubAssetRef, tags: tuple[bytes, ...], output: bytes) -> GitHubAssetRef:
        rows = _tag_oids(output, tags)
        for tag in tags:
            if tag in rows:
                pin = GitHubAssetRef(ref.repository, rows.get(tag + b'^{}', rows[tag]), ref.path)
                self._snapshot(pin)  # An advertised tag may point to a tree or blob, not a commit.
                return pin
        raise AssetResolutionError('No scoped or repository release tag exists for this version.')


def github_asset_resolver(cache_root: Path) -> GitHubAssetResolver:
    """Compose a GitHub resolver with a caller-selected private local cache."""
    return GitHubAssetResolver(GitHubAssetCache(cache_root))
