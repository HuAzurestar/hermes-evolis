"""Create and verify Run-local Git worktrees; never use a model-selected cwd."""

import os
from pathlib import Path
import re
import subprocess

from dotenv import dotenv_values


class WorkspaceError(ValueError):
    """The configured repository or the frozen workspace cannot be used."""


_GITHUB_REPO = re.compile(r'[A-Za-z0-9-]+/([A-Za-z0-9][A-Za-z0-9_.-]*)', re.ASCII)
_WINDOWS_RESERVED = re.compile(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', re.I | re.ASCII)


def github_repository(value):
    """Validate a GitHub slug that can also name a portable worktree directory."""
    match = _GITHUB_REPO.fullmatch(value) if isinstance(value, str) else None
    return bool(match and not match[1].endswith('.') and not _WINDOWS_RESERVED.fullmatch(match[1].split('.')[0]))


def github_origin(repo):
    """Return the literal canonical HTTPS origin and slug; do not query the remote."""
    urls = _git(repo, 'config', '--null', '--get-all', 'remote.origin.url').split('\0')
    url = urls[0] if len(urls) == 2 else ''
    prefix = 'https://github.com/'
    if not url.startswith(prefix) or not url.endswith('.git') or not github_repository(url[len(prefix):-4]):
        raise WorkspaceError('Development requires a unique HTTPS GitHub origin with a portable repository name.')
    return url, url[len(prefix):-4]


class GitCommandFailure(WorkspaceError):
    """Safe diagnostics; never publish argv, stdout, stderr or credentials."""

    def __init__(self, command, exc):
        super().__init__(f'Git {command} failed in the configured repository/worktree.')
        if isinstance(exc, subprocess.TimeoutExpired):
            self.facts = {'kind': 'timeout'}
        elif isinstance(exc, subprocess.CalledProcessError):
            self.facts = {'kind': 'exit', 'exit_code': exc.returncode}
        else:
            self.facts = {'kind': 'spawn', **{key: getattr(exc, key) for key in ('errno', 'winerror')
                                             if type(getattr(exc, key, None)) is int}}
        self.facts['command'] = command if command in ('push', 'ls-remote', 'fetch') else 'git'


def _git(cwd, *args):
    # An inherited GIT_DIR, index, config override, etc. must not retarget Git.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    env['GIT_TERMINAL_PROMPT'] = '0'
    # Git for Windows ships /dev/null in its path namespace, too.
    command = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false', *args]
    try:
        result = subprocess.run(command, cwd=cwd, env=env, capture_output=True,
                                encoding='utf-8', errors='replace', check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitCommandFailure(args[0], exc) from exc
    return result.stdout.rstrip('\r\n')


def _identity(path):
    def git_path(flag):
        return Path(_git(path, 'rev-parse', '--path-format=absolute', flag)).resolve(strict=True)

    if git_path('--show-toplevel') != path:
        raise WorkspaceError('Expected the root of a Git working tree.')
    return git_path('--git-common-dir'), git_path('--git-dir')


def _settings(profile_root):
    keys = ('TEST_REPO_DIR', 'WORKSPACE_ROOT')
    # Prefer the owning Profile; an Evolis-launched host can also read the
    # launcher's .env by absolute filename, even if its cwd changes.
    files = [profile_root / '.env']
    if source := os.environ.get('EVOLIS_LAUNCHER_ENV_FILE'):
        files.append(Path(source))
    for file in files:
        config = dotenv_values(file, interpolate=False, encoding='utf-8-sig')
        if any(key in config for key in keys):
            repo_dir, workspace_root = (config.get(key) for key in keys)
            if not repo_dir or not workspace_root:
                break
            return tuple((file.parent / Path(value).expanduser()).resolve()
                         for value in (repo_dir, workspace_root))
    raise WorkspaceError('Git workflows require TEST_REPO_DIR and WORKSPACE_ROOT in the same .env.')


def create_workspace(profile_root, run_id, *, nested=False, selection=None):
    """Provision a Run from a trusted pre-resolved pair, or legacy Profile settings."""
    repo, root = _settings(profile_root) if selection is None else selection
    if root.is_relative_to(repo):
        raise WorkspaceError('WORKSPACE_ROOT must be outside TEST_REPO_DIR.')
    common, _ = _identity(repo)
    base_sha = _git(repo, 'rev-parse', '--verify', 'HEAD^{commit}')
    if not re.fullmatch(r'(?:[0-9a-f]{40}|[0-9a-f]{64})', base_sha):
        raise WorkspaceError('Git did not return a full commit SHA for HEAD.')
    name = github_origin(repo)[1].split('/')[1] if nested else None
    root.mkdir(parents=True, exist_ok=True)
    path = root / run_id
    container = None
    if name is not None:
        path.mkdir()
        container, path = path, path / name
    # Reserve a new empty directory; never adopt, replace or force-remove one.
    added = False
    reserved = False
    try:
        path.mkdir()
        reserved = True
        _git(repo, 'worktree', 'add', '--detach', '--', str(path), base_sha)
        added = True
        actual_common, git_dir = _identity(path)
        if actual_common != common or _git(path, 'rev-parse', 'HEAD') != base_sha:
            raise WorkspaceError('Git worktree does not match the pinned repository and base.')
    except BaseException:
        if added:
            discard_workspace({'repo_dir': str(repo), 'worktree': str(path)})
        elif reserved:
            try:
                path.rmdir()  # Only if still empty after a failed Git command.
            except OSError:
                pass
        if container is not None:
            try:
                container.rmdir()
            except OSError:
                pass
        raise
    return {'repo_dir': str(repo), 'base_sha': base_sha, 'worktree': str(path),
            'git_common_dir': str(common), 'git_dir': str(git_dir),
            **({'run_container': str(container)} if container is not None else {})}


def discard_workspace(binding):
    try:
        _git(Path(binding['repo_dir']), 'worktree', 'remove', '--', binding['worktree'])
        if container := binding.get('run_container'):
            Path(container).rmdir()
    except (WorkspaceError, OSError):
        pass  # Preserve any dirty/unconfirmed workspace instead of forcing removal.


def bound_worktree(binding, requested):
    if not binding:
        raise WorkspaceError('This Run has no bound Git worktree.')
    path = Path(binding['worktree'])
    try:
        if requested is not None:
            candidate = Path(requested)
            if not candidate.is_absolute() or candidate.resolve(strict=True) != path:
                raise WorkspaceError('cwd must be the bound Run worktree root.')
        if path.resolve(strict=True) != path or _identity(path) != (
                Path(binding['git_common_dir']), Path(binding['git_dir'])):
            raise WorkspaceError('Bound Run worktree identity no longer matches.')
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError('Requested or bound Run worktree is unavailable.') from exc
    return path


def git_status(cwd, args):
    if args:
        raise WorkspaceError('evolis_git_status accepts only an optional cwd.')
    return {'status': _git(cwd, 'status', '--porcelain=v1', '--untracked-files=all', '--ignore-submodules=all')}


# Only trusted, worktree-aware handlers belong here. Do not forward to the
# general Hermes registry (whose tools may choose their own OS/backend/cwd).
WORKSPACE_TOOLS = {'evolis_git_status': git_status}
