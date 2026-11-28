"""Resolve trusted Git repositories and create and verify Run-local worktrees."""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

from dotenv import dotenv_values


class WorkspaceError(ValueError):
    """The configured repository or the frozen workspace cannot be used."""


_GITHUB_REPO = re.compile(r'[A-Za-z0-9-]+/([A-Za-z0-9][A-Za-z0-9_.-]*)', re.ASCII)
_WINDOWS_RESERVED = re.compile(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', re.I | re.ASCII)
_WORKFLOW = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,79}')
EVOLIS_REPO = 'HuAzurestar/hermes-evolis'
GENERIC = 'generic-pr-development'
EVOLIS = 'evolis-development'
WORKFLOWS = (GENERIC, EVOLIS)
REPOSITORIES = Path('evolis/repositories.json')


def workflow_for(repo):
    return EVOLIS if repo.casefold() == EVOLIS_REPO.casefold() else GENERIC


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


def require_github_origin(cwd, url):
    for options in (('config', '--get-all', 'remote.origin.url'), ('remote', 'get-url', '--all', 'origin'),
                    ('remote', 'get-url', '--push', '--all', 'origin')):
        if _git(cwd, *options) != url:
            raise WorkspaceError('GitHub delivery requires the exact configured HTTPS origin for fetch and push.')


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


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError('Duplicate repository registry key.')
    return result


def _registry_entries(root, rows):
    if not isinstance(rows, list):
        raise ValueError('Expected a list of repository entries.')
    result = {}
    for row in rows:
        fields = {'repository', 'repo_dir', 'workspace_root'}
        if (not isinstance(row, dict) or not fields <= row.keys()
                or row.keys() - (fields | {'default_workflow', 'allow_merge'})
                or not github_repository(row['repository'])
                or type(row.get('allow_merge', False)) is not bool):
            raise ValueError('Invalid repository registry entry.')
        slug = row['repository']
        key = slug.casefold()
        if key in result:
            raise WorkspaceError('Duplicate repository slug in Profile evolis/repositories.json.')
        default = row.get('default_workflow')
        if ('default_workflow' in row and (not isinstance(default, str) or not _WORKFLOW.fullmatch(default)
                                           or default in WORKFLOWS and default != workflow_for(slug))):
            raise ValueError('Invalid default workflow for the repository.')
        paths = []
        for field in ('repo_dir', 'workspace_root'):
            value = row[field]
            if (not isinstance(value, str) or not value.strip()
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise ValueError('Invalid repository registry path.')
            paths.append((root / Path(value).expanduser()).resolve())
        repo, workspaces = paths
        if workspaces.is_relative_to(repo):
            raise ValueError('The workspace root must be outside the source checkout.')
        result[key] = (row, (repo, workspaces))
    return result


def _load_repository_registry(root):
    path = root / REPOSITORIES
    try:
        raw = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError as exc:
        if not path.is_symlink():
            return None  # Only a missing registry enables the paired .env fallback.
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    except (OSError, ValueError) as exc:
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc
    try:
        config = json.loads(raw, object_pairs_hook=_unique_keys)
        rows = config['repositories'] if isinstance(config, dict) and config.keys() == {'repositories'} else None
        return _registry_entries(root, rows)
    except WorkspaceError:
        raise
    except (OSError, ValueError, RuntimeError, RecursionError) as exc:
        raise WorkspaceError('Invalid Profile evolis/repositories.json.') from exc


def _repository_selections(entries):
    return {key: (row['repository'], paths, row.get('default_workflow')) for key, (row, paths) in entries.items()}


def repository_registry(root):
    """Read the registry's Git selections without changing the selection contract."""
    entries = _load_repository_registry(root)
    return None if entries is None else _repository_selections(entries)


def repository_merge_allowed(root, repository):
    """Return live merge permission, or None only for an absent registry.

    An existing registry with no matching row or no explicit grant denies.
    Invalid configuration raises WorkspaceError and must never enable fallback.
    """
    if not github_repository(repository):
        raise WorkspaceError('Expected a GitHub repository as owner/name.')
    entries = _load_repository_registry(root)
    if entries is None:
        return None
    entry = entries.get(repository.casefold())
    return entry is not None and entry[0].get('allow_merge') is True


def repository_settings(root):
    """Read editable settings, retaining configured path spellings."""
    entries = _load_repository_registry(root)
    return {key: row for key, (row, _) in (entries or {}).items()}


def save_repository_settings(root, rows, *, verify_repository=None, before_replace=None):
    """Validate and atomically save operator-owned settings; caller holds the writer lock."""
    path = root / REPOSITORIES
    temporary = None
    try:
        entries = _registry_entries(root, rows)
        if verify_repository is not None:
            # Reuse the same local checkout and origin checks as Run creation.
            select_repository(root, _repository_selections(entries), verify_repository)
        if path.is_symlink():
            raise WorkspaceError('Refusing to replace a linked repository registry.')
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({'repositories': rows}, stream, indent=2)
            stream.write('\n')
        if before_replace is not None:
            before_replace()
        os.replace(temporary, path)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceError('Could not save the Profile repository registry.') from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def select_repository(root, entries, repository):
    """Return the verified GitHub slug, path pair and optional default workflow."""
    if repository is not None and not github_repository(repository):
        raise WorkspaceError('Select a GitHub repository as owner/name.')
    if entries is None:
        selection = _settings(root)
        default = None
    else:
        if not entries:
            raise WorkspaceError('Invalid Profile Git workflow configuration: no repositories are registered.')
        if repository is None:
            if len(entries) != 1:
                slugs = ', '.join(row[0] for _, row in sorted(entries.items()))
                raise WorkspaceError(f'Multiple Git repositories are configured. Select an explicit repository: {slugs}.')
            repository = next(iter(entries))
        entry = entries.get(repository.casefold())
        if entry is None:
            raise WorkspaceError('The selected repository is not registered in this Profile.')
        _, selection, default = entry
    repo, workspaces = selection
    if workspaces.is_relative_to(repo):
        raise WorkspaceError('The workspace root must be outside the source checkout.')
    _identity(repo)
    url, actual = github_origin(repo)
    if repository is not None and actual.casefold() != repository.casefold():
        raise WorkspaceError('The selected repository does not match the local Git origin.')
    require_github_origin(repo, url)
    return actual, selection, default


def create_workspace(profile_root, run_id, *, nested=False, selection=None):
    """Provision a Run from a pre-resolved pair or select from Profile settings."""
    if selection is None:
        entries = repository_registry(profile_root)
        # Old local-only workflows are allowed .env checkouts with no GitHub origin.
        selection = _settings(profile_root) if entries is None else select_repository(profile_root, entries, None)[1]
    repo, root = selection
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
